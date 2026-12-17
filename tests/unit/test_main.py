"""Unit tests for log_sync.main."""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
from concurrent.futures import Future
from pathlib import Path

import pytest
import yaml

from log_sync.audit import AuditLogger
from log_sync.config import (
    EXIT_CIRCUIT_BREAKER,
    EXIT_CONFIG_ERROR,
    EXIT_OK,
)
from log_sync.main import LockAlreadyHeldError, SingleInstanceLock, SyncScheduler, main
from log_sync.runner import CircuitBreaker, RunResult
from tests.conftest import make_app_config, make_global_dict, make_s3_dict, make_target_dict


def _ok_result(status: str = "ok", lockout_match: str | None = None) -> RunResult:
    return RunResult(
        status=status,  # type: ignore[arg-type]
        exit_code=0 if status in ("ok", "idle") else 1,
        duration_sec=0.05,
        files_transferred=1 if status == "ok" else 0,
        bytes_transferred=100 if status == "ok" else 0,
        errors=0 if status in ("ok", "idle") else 1,
        error_summary="" if status in ("ok", "idle") else "failed",
        lockout_match=lockout_match,
        raw_stderr_tail=[],
    )


def test_single_instance_lock_truncates_and_blocks_second(tmp_path: Path) -> None:
    """SingleInstanceLock truncates PID file and raises LockAlreadyHeldError on contention."""
    lock_path = tmp_path / "nested" / ".sync.lock"
    lock1 = SingleInstanceLock(lock_path)
    lock2 = SingleInstanceLock(lock_path)

    with lock1:
        lines = lock_path.read_text(encoding="utf-8").splitlines()
        assert len(lines) == 1
        assert lines[0] == str(os.getpid())
        with pytest.raises(LockAlreadyHeldError):
            lock2.acquire()

    # Re-acquiring again truncates rather than appending
    with lock2:
        lines_after = lock_path.read_text(encoding="utf-8").splitlines()
        assert len(lines_after) == 1


def test_per_ip_serialization_and_configurable_limit(tmp_path: Path) -> None:
    """Enforces max_concurrent_per_ip=1 serialization and allows >1 when configured."""
    # 1. Default max_concurrent_per_ip=1 => never concurrent on same IP
    cfg = make_app_config(
        global_overrides={
            "max_concurrent_targets": 4,
            "max_concurrent_per_ip": 1,
            "tick_interval_sec": 0.1,
        },
        targets=[
            make_target_dict(name="t1", ip="10.10.1.99", username="u1"),
            make_target_dict(name="t2", ip="10.10.1.99", username="u2"),
        ],
        tmp_path=tmp_path / "c1",
    )
    active = 0
    max_active = 0
    lock = threading.Lock()
    order: list[str] = []

    class _Runner:
        def terminate_all_active(self, grace_sec: float = 5.0) -> None:
            pass

        def execute(self, inv, timeout_sec, missing_is_idle, shutdown_event):
            nonlocal active, max_active
            with lock:
                active += 1
                max_active = max(max_active, active)
                order.append(inv.source_uri)
            time.sleep(0.15)
            with lock:
                active -= 1
            return _ok_result("ok")

    audit = AuditLogger(tmp_path / "c1" / "logs", "r1", 30, [])
    sched = SyncScheduler(cfg, _Runner(), audit, CircuitBreaker(), run_once=True)  # type: ignore[arg-type]
    rc = sched.run()
    assert rc == EXIT_OK
    assert max_active == 1
    assert len(order) == 2

    # 2. max_concurrent_per_ip=2 with 3 targets on same IP => max 2 concurrent
    cfg2 = make_app_config(
        global_overrides={
            "max_concurrent_targets": 4,
            "max_concurrent_per_ip": 2,
            "tick_interval_sec": 0.1,
        },
        targets=[
            make_target_dict(name="t1", ip="10.10.1.99", username="u1"),
            make_target_dict(name="t2", ip="10.10.1.99", username="u2"),
            make_target_dict(name="t3", ip="10.10.1.99", username="u3"),
        ],
        tmp_path=tmp_path / "c2",
    )
    active = 0
    max_active = 0
    order.clear()
    sched2 = SyncScheduler(
        cfg2,
        _Runner(),  # type: ignore[arg-type]
        AuditLogger(tmp_path / "c2" / "logs", "r2", 30, []),
        CircuitBreaker(),
        run_once=True,
    )
    assert sched2.run() == EXIT_OK
    assert max_active == 2
    assert len(order) == 3


def test_startup_auth_serialization_blocks_second_on_lockout(tmp_path: Path) -> None:
    """Two targets sharing (domain, username) run serially on first tick; lockout stops second."""
    cfg = make_app_config(
        global_overrides={"max_concurrent_targets": 4, "tick_interval_sec": 0.1},
        targets=[
            make_target_dict(name="t1", ip="10.10.1.11", domain="FACTORY", username="svc"),
            make_target_dict(name="t2", ip="10.10.1.12", domain="FACTORY", username="svc"),
        ],
        tmp_path=tmp_path,
    )
    executed: list[str] = []

    class _Runner:
        def terminate_all_active(self, grace_sec: float = 5.0) -> None:
            pass

        def execute(self, inv, timeout_sec, missing_is_idle, shutdown_event):
            executed.append(inv.dest_uri)
            return _ok_result("lockout", lockout_match="STATUS_ACCOUNT_LOCKED_OUT")

    audit = AuditLogger(tmp_path / "logs", "r2", 30, [])
    sched = SyncScheduler(cfg, _Runner(), audit, CircuitBreaker(), run_once=True)  # type: ignore[arg-type]
    rc = sched.run()
    assert rc == EXIT_CIRCUIT_BREAKER
    assert len(executed) == 1
    assert "/t1/" in executed[0]


def test_scoped_circuit_breaker_domain_vs_local(tmp_path: Path) -> None:
    """Domain lockout returns EXIT_CIRCUIT_BREAKER; local lockout quarantines only that target."""
    # Case 1: AD domain lockout cancels other targets and returns 20
    cfg_domain = make_app_config(
        global_overrides={"max_concurrent_targets": 2, "tick_interval_sec": 0.1},
        targets=[
            make_target_dict(name="bad_ad", ip="10.10.1.11", domain="FACTORY", username="svc"),
            make_target_dict(name="other_pc", ip="10.10.1.22", domain=None, username="localu"),
        ],
        tmp_path=tmp_path / "d",
    )
    terminated_called = threading.Event()

    class _DomainRunner:
        def terminate_all_active(self, grace_sec: float = 5.0) -> None:
            terminated_called.set()

        def execute(self, inv, timeout_sec, missing_is_idle, shutdown_event):
            if "/bad_ad/" in inv.dest_uri:
                return _ok_result("lockout", lockout_match="0xc0000234")
            time.sleep(0.2)
            return _ok_result("ok")

    sched_d = SyncScheduler(
        cfg_domain,
        _DomainRunner(),  # type: ignore[arg-type]
        AuditLogger(tmp_path / "d" / "logs", "rd", 30, []),
        CircuitBreaker(),
        run_once=True,
    )
    assert sched_d.run() == EXIT_CIRCUIT_BREAKER
    assert terminated_called.is_set()

    # Case 2: Local account lockout quarantines only local_bad (and siblings sharing creds) while healthy_pc completes
    cfg_local = make_app_config(
        global_overrides={"max_concurrent_targets": 2, "tick_interval_sec": 0.1},
        targets=[
            make_target_dict(name="local_bad", ip="10.10.1.31", domain=None, username="bad"),
            make_target_dict(name="local_bad_share2", ip="10.10.1.31", domain=None, username="bad", smb_share="OtherShare"),
            make_target_dict(name="healthy_pc", ip="10.10.1.32", domain=None, username="good"),
        ],
        tmp_path=tmp_path / "l",
    )
    ran: list[str] = []

    class _LocalRunner:
        def terminate_all_active(self, grace_sec: float = 5.0) -> None:
            pass

        def execute(self, inv, timeout_sec, missing_is_idle, shutdown_event):
            ran.append(inv.dest_uri)
            if "/local_bad/" in inv.dest_uri or "/local_bad_share2/" in inv.dest_uri:
                return _ok_result(
                    "lockout",
                    lockout_match="The attempted logon is invalid",
                )
            return _ok_result("ok")

    breaker = CircuitBreaker()
    sched_l = SyncScheduler(
        cfg_local,
        _LocalRunner(),  # type: ignore[arg-type]
        AuditLogger(tmp_path / "l" / "logs", "rl", 30, []),
        breaker,
        run_once=True,
    )
    assert sched_l.run() == EXIT_OK
    assert breaker.is_tripped() is False
    assert breaker.is_quarantined(cfg_local.targets[0]) is True
    assert breaker.is_quarantined(cfg_local.targets[1]) is True
    assert breaker.is_quarantined(cfg_local.targets[2]) is False
    # Startup auth canary must quarantine local_bad_share2 after 1 attempt on local_bad
    assert sum("/local_bad" in u for u in ran) == 1
    assert any("/healthy_pc/" in u for u in ran)


def test_audit_isolation_and_future_done_callback(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Audit OSError on rollover subpath 1 still runs subpath 2; future exceptions log to stderr."""
    cfg = make_app_config(
        global_overrides={"tick_interval_sec": 0.1},
        targets=[
            make_target_dict(
                name="rollover_t",
                date_format="%Y-%m-%d",
                rollover_window_min=60,
                polling_interval_sec=300,
                min_age="90s",
                timeout_sec=180,
            )
        ],
        tmp_path=tmp_path,
    )
    calls: list[str] = []

    class _Runner:
        def terminate_all_active(self, grace_sec: float = 5.0) -> None:
            pass

        def execute(self, inv, timeout_sec, missing_is_idle, shutdown_event):
            calls.append(inv.dest_uri)
            return _ok_result("ok")

    class _FailingAudit:
        def __init__(self) -> None:
            self.count = 0

        def log_event(self, **kwargs) -> None:
            self.count += 1
            if self.count == 1:
                raise OSError("disk full")

    sched = SyncScheduler(
        cfg,
        _Runner(),  # type: ignore[arg-type]
        _FailingAudit(),  # type: ignore[arg-type]
        CircuitBreaker(),
        run_once=True,
    )
    # Mock resolve_folder_subpaths to guarantee 2 rollover subpaths regardless of wall clock
    from log_sync import main as main_mod

    orig_resolve = main_mod.resolve_folder_subpaths
    main_mod.resolve_folder_subpaths = lambda *a, **kw: ["2026-12-15", "2026-12-16"]
    try:
        rc = sched.run()
    finally:
        main_mod.resolve_folder_subpaths = orig_resolve

    assert rc == EXIT_OK
    assert len(calls) == 2

    # Uncaught future exception via done callback
    bad_fut: Future[None] = Future()
    bad_fut.set_exception(RuntimeError("boom inside worker"))
    sched._on_future_done("rollover_t", bad_fut)

    err = capsys.readouterr().err
    assert "disk full" in err
    assert "boom inside worker" in err


def test_consecutive_idle_watchdog(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Emits stderr warning when a dated target stays idle longer than idle_alert_hours."""
    cfg = make_app_config(
        global_overrides={"idle_alert_hours": 1, "tick_interval_sec": 0.1},
        targets=[make_target_dict(name="dated_t", date_format="%Y-%m-%d")],
        tmp_path=tmp_path,
    )

    class _IdleRunner:
        def terminate_all_active(self, grace_sec: float = 5.0) -> None:
            pass

        def execute(self, inv, timeout_sec, missing_is_idle, shutdown_event):
            return _ok_result("idle")

    sched = SyncScheduler(
        cfg,
        _IdleRunner(),  # type: ignore[arg-type]
        AuditLogger(tmp_path / "logs", "ri", 30, []),
        CircuitBreaker(),
        run_once=True,
    )
    # Seed _idle_since 2 hours in the past
    sched._idle_since["dated_t"] = time.time() - 7200
    assert sched.run() == EXIT_OK
    err = capsys.readouterr().err
    assert "continuously idle" in err
    assert "dated_t" in err


def test_signal_handler_only_sets_shutdown_event(tmp_path: Path) -> None:
    """SIGINT/SIGTERM handler sets shutdown_event cleanly."""
    cfg = make_app_config(tmp_path=tmp_path)

    class _NoopRunner:
        def terminate_all_active(self, grace_sec: float = 5.0) -> None:
            pass

    sched = SyncScheduler(
        cfg,
        _NoopRunner(),  # type: ignore[arg-type]
        AuditLogger(tmp_path / "logs", "rs", 30, []),
        CircuitBreaker(),
    )
    sched.install_signal_handlers()
    try:
        assert not sched.shutdown_event.is_set()
        os.kill(os.getpid(), signal.SIGTERM)
        assert sched.shutdown_event.is_set()
    finally:
        signal.signal(signal.SIGTERM, signal.SIG_DFL)
        signal.signal(signal.SIGINT, signal.SIG_DFL)


def test_cli_missing_secrets_and_missing_files_fail_fast(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Missing S3 env or AWS creds (when not --dry-run / no ~/.aws) fail with exit 10; CLI creds and --dry-run work."""
    cfg_path = tmp_path / "targets.yaml"
    cfg_data = {
        "targets": [
            make_target_dict(password_obscured="OBSCURED_PW_TEST")
        ],
    }
    cfg_path.write_text(yaml.safe_dump(cfg_data), encoding="utf-8")

    # Stub subprocess.run for `rclone --version` so unit test doesn't depend on PATH
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *a, **kw: subprocess.CompletedProcess(a[0], 0, stdout="rclone v1.76.1\n", stderr=""),
    )
    empty_home = tmp_path / "empty_home"
    empty_home.mkdir()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(empty_home))
    monkeypatch.setenv("LOCK_FILE", str(tmp_path / ".sync.lock"))
    monkeypatch.setenv("LOG_DIR", str(tmp_path / "logs"))
    monkeypatch.delenv("AWS_ACCESS_KEY_ID", raising=False)
    monkeypatch.delenv("AWS_SECRET_ACCESS_KEY", raising=False)
    monkeypatch.delenv("AWS_SHARED_CREDENTIALS_FILE", raising=False)
    monkeypatch.delenv("AWS_CONFIG_FILE", raising=False)

    # Missing S3_BUCKET fails --validate-only with exit 10
    monkeypatch.delenv("S3_BUCKET", raising=False)
    assert main(["--config", str(cfg_path), "--validate-only"]) == EXIT_CONFIG_ERROR
    monkeypatch.setenv("S3_BUCKET", "plant-raw-logs")

    # Missing S3_PREFIX fails --validate-only with exit 10
    monkeypatch.delenv("S3_PREFIX", raising=False)
    assert main(["--config", str(cfg_path), "--validate-only"]) == EXIT_CONFIG_ERROR
    monkeypatch.setenv("S3_PREFIX", "production/line1")

    # --validate-only succeeds without AWS keys when S3_BUCKET & S3_PREFIX are set
    assert main(["--config", str(cfg_path), "--validate-only"]) == EXIT_OK

    # --once fails fast when neither AWS env keys nor ~/.aws exist
    assert main(["--config", str(cfg_path), "--once"]) == EXIT_CONFIG_ERROR

    # --dry-run --once is allowed even without AWS keys or ~/.aws
    monkeypatch.setattr(SyncScheduler, "run", lambda self: EXIT_OK)
    assert main(["--config", str(cfg_path), "--dry-run", "--once"]) == EXIT_OK

    # --once succeeds without env keys when AWS CLI ~/.aws/credentials exists
    aws_dir = empty_home / ".aws"
    aws_dir.mkdir()
    (aws_dir / "credentials").write_text("[default]\naws_access_key_id=x\naws_secret_access_key=y\n")
    assert main(["--config", str(cfg_path), "--once"]) == EXIT_OK

    # Missing password_obscured in YAML fails config validation with exit 10
    bad_cfg_path = tmp_path / "bad_targets.yaml"
    bad_data = {
        "targets": [make_target_dict(password_obscured=None)],
    }
    bad_cfg_path.write_text(yaml.safe_dump(bad_data), encoding="utf-8")
    assert main(["--config", str(bad_cfg_path), "--validate-only"]) == EXIT_CONFIG_ERROR

    # Missing config file or explicit missing --env-file fails fast
    assert main(["--config", str(tmp_path / "missing.yaml"), "--validate-only"]) == EXIT_CONFIG_ERROR
    assert (
        main(
            [
                "--config",
                str(cfg_path),
                "--env-file",
                str(tmp_path / "missing.env"),
                "--validate-only",
            ]
        )
        == EXIT_CONFIG_ERROR
    )


def test_pending_file_written_before_rclone_and_recovered_after_crash(tmp_path: Path) -> None:
    """Writes pending file before rclone copy, cleans up on success, and replays after crash."""
    script_path = tmp_path / "pp.sh"
    calls_log = tmp_path / "pp_calls.jsonl"
    # First configure script to fail (simulating crash/death after rclone copy)
    script_path.write_text(
        "#!/usr/bin/env bash\n"
        "set -euo pipefail\n"
        "echo \"$*\" >> " + repr(str(calls_log)) + "\n"
        "exit 1\n",
        encoding="utf-8",
    )
    script_path.chmod(0o755)

    cfg = make_app_config(
        global_overrides={
            "post_process_script": str(script_path),
            "post_process_timeout_sec": 30,
        },
        s3_overrides={
            "bucket": "plant-raw-logs",
            "prefix": "temp/jabil",
            "dest_prefix": "production/plant1/lineA",
        },
        targets=[
            make_target_dict(
                name="aoi",
                smb_share="shared",
                smb_subpath="per_board",
                max_depth=2,
            )
        ],
        tmp_path=tmp_path,
    )

    pending_dir = tmp_path / "logs" / "pending"
    observed_pre_rclone: list[dict] = []

    class _Runner:
        def terminate_all_active(self, grace_sec: float = 5.0) -> None:
            pass

        def execute(self, inv, timeout_sec, missing_is_idle, shutdown_event):
            # Assert pending file ALREADY exists before rclone copy finishes
            files = sorted(pending_dir.glob("*.json"))
            assert len(files) == 1
            data = json.loads(files[0].read_text(encoding="utf-8"))
            observed_pre_rclone.append(data)
            res = _ok_result("ok")
            res.transferred_files = [
                {
                    "path": "BOARD_01/img.jpg",
                    "size": 100,
                    "modified_time": "2026-12-17T09:00:00Z",
                    "action": "Copied (new)",
                }
            ]
            return res

    audit = AuditLogger(tmp_path / "logs", "r1", 30, [])
    sched = SyncScheduler(cfg, _Runner(), audit, CircuitBreaker(), run_once=True)  # type: ignore[arg-type]
    assert sched.run() == EXIT_OK

    assert len(observed_pre_rclone) == 1
    pre = observed_pre_rclone[0]
    assert pre["state"] == "rclone_started"
    assert pre["temp_source_prefix"] == "temp/jabil/aoi/shared/per_board"
    assert pre["actual_destination_uri"] == "s3://plant-raw-logs/production/plant1/lineA"
    assert pre["resolved_final_root"] == "production/plant1/lineA/aoi"
    assert pre["modified_details"]["modified_after_utc"]

    # Because post-process failed, pending file MUST remain on disk with postprocess_pending
    leftover = list(pending_dir.glob("*.json"))
    assert len(leftover) == 1
    post_data = json.loads(leftover[0].read_text(encoding="utf-8"))
    assert post_data["state"] == "postprocess_pending"
    assert post_data["modified_details"]["transferred_files"][0]["s3_key"] == (
        "temp/jabil/aoi/shared/per_board/BOARD_01/img.jpg"
    )

    # Fix post-process script (intentionally 0o644 non-executable to verify bash invocation)
    script_path.write_text(
        "#!/usr/bin/env bash\n"
        "set -euo pipefail\n"
        "echo \"RECOVER:$*\" >> " + repr(str(calls_log)) + "\n"
        "exit 0\n",
        encoding="utf-8",
    )
    script_path.chmod(0o644)

    class _IdleRunner:
        def terminate_all_active(self, grace_sec: float = 5.0) -> None:
            pass

        def execute(self, inv, timeout_sec, missing_is_idle, shutdown_event):
            return _ok_result("idle")

    sched2 = SyncScheduler(cfg, _IdleRunner(), audit, CircuitBreaker(), run_once=True)  # type: ignore[arg-type]
    assert sched2.run() == EXIT_OK
    assert list(pending_dir.glob("*.json")) == []
    assert "RECOVER:" in calls_log.read_text(encoding="utf-8")


def test_dry_run_skips_pending_files_and_post_process(tmp_path: Path) -> None:
    """--dry-run must not write pending files or invoke post-process-s3.sh."""
    marker = tmp_path / "pp_ran"
    script_path = tmp_path / "pp.sh"
    script_path.write_text(f"#!/usr/bin/env bash\ntouch {str(marker)!r}\n", encoding="utf-8")
    script_path.chmod(0o755)

    cfg = make_app_config(
        global_overrides={"post_process_script": str(script_path)},
        s3_overrides={
            "bucket": "plant-raw-logs",
            "prefix": "temp/jabil",
            "dest_prefix": "production/plant1",
        },
        tmp_path=tmp_path,
    )

    class _Runner:
        def terminate_all_active(self, grace_sec: float = 5.0) -> None:
            pass

        def execute(self, inv, timeout_sec, missing_is_idle, shutdown_event):
            assert not (tmp_path / "logs" / "pending").exists()
            return _ok_result("ok")

    audit = AuditLogger(tmp_path / "logs", "r1", 30, [])
    sched = SyncScheduler(
        cfg, _Runner(), audit, CircuitBreaker(), dry_run=True, run_once=True  # type: ignore[arg-type]
    )
    assert sched.run() == EXIT_OK
    assert not marker.exists()


def test_cli_via_envinit_wrapper_decrypts_env_and_fails_fast(tmp_path: Path) -> None:
    """CLI invocation through bin/envinit --env-file decrypts AWS/S3 vars before main.py runs."""
    rclone_bin = shutil.which("rclone")
    envinit_bin = Path(__file__).resolve().parents[2] / "bin" / "envinit"
    if rclone_bin is None or not envinit_bin.is_file():
        pytest.skip("rclone or bin/envinit not available")

    def _encrypt(plain: str, salt: str) -> str:
        obscured = subprocess.check_output([rclone_bin, "obscure", plain], text=True).strip()
        return f"{salt}+{obscured}"

    cfg_path = tmp_path / "targets.yaml"
    cfg_path.write_text(
        yaml.safe_dump(
            {
                "targets": [
                    make_target_dict(
                        ip="127.0.0.1",
                        port=1,
                        contimeout_sec=5,
                        timeout_sec=30,
                        password_obscured="OBSCURED_PW_TEST",
                    )
                ]
            }
        ),
        encoding="utf-8",
    )

    aws_id = "AKIACLIENVINIT99"
    aws_secret = "SECRETCLIENVINIT99"
    s3_bucket = "cli-test-bucket"
    s3_prefix = "plant/cli1"
    logs_dir = tmp_path / "logs"

    env_path = tmp_path / ".env"
    env_path.write_text(
        "\n".join(
            [
                f"S3_BUCKET={_encrypt(s3_bucket, 's3salt01')}",
                f"S3_PREFIX={_encrypt(s3_prefix, 's3salt02')}",
                f"AWS_ACCESS_KEY_ID={_encrypt(aws_id, 'awskey01')}",
                f"AWS_SECRET_ACCESS_KEY={_encrypt(aws_secret, 'awssec02')}",
                f"LOCK_FILE={tmp_path / '.sync.lock'}",
                f"LOG_DIR={logs_dir}",
                f"RCLONE_BINARY={rclone_bin}",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    clean_env = {
        k: v
        for k, v in os.environ.items()
        if k
        not in (
            "S3_BUCKET",
            "S3_PREFIX",
            "AWS_ACCESS_KEY_ID",
            "AWS_SECRET_ACCESS_KEY",
            "AWS_SESSION_TOKEN",
            "LOCK_FILE",
            "LOG_DIR",
            "RCLONE_BINARY",
        )
    }

    proc = subprocess.run(
        [
            str(envinit_bin),
            "--env-file",
            str(env_path),
            sys.executable,
            "-m",
            "log_sync.main",
            "--config",
            str(cfg_path),
            "--once",
        ],
        cwd=tmp_path,
        env=clean_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"{proc.stdout}\n{proc.stderr}"
    assert f"s3_prefix={s3_bucket}/{s3_prefix}" in proc.stdout

    from datetime import datetime, timezone

    now_utc = datetime.now(timezone.utc)
    csv_text = (logs_dir / f"audit-{now_utc.strftime('%Y-%m')}.csv").read_text(encoding="utf-8")
    jsonl_text = (logs_dir / "runs" / f"{now_utc.strftime('%Y-%m-%d')}.jsonl").read_text(
        encoding="utf-8"
    )
    for text in (csv_text, jsonl_text):
        assert aws_id not in text
        assert aws_secret not in text

    # Missing --env-file fails fast before Python starts
    proc_missing = subprocess.run(
        [
            str(envinit_bin),
            "--env-file",
            str(tmp_path / "missing.env"),
            sys.executable,
            "-m",
            "log_sync.main",
            "--config",
            str(cfg_path),
            "--validate-only",
        ],
        env=clean_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_missing.returncode == 1
    assert "envinit:" in proc_missing.stderr

    # Bad obscured payload fails fast before Python starts
    bad_env = tmp_path / "bad.env"
    bad_env.write_text("AWS_SECRET_ACCESS_KEY=salt1234+AAAAAAAAAAAAAAAAAAAAAAAA\n", encoding="utf-8")
    proc_bad = subprocess.run(
        [
            str(envinit_bin),
            "--env-file",
            str(bad_env),
            sys.executable,
            "-m",
            "log_sync.main",
            "--config",
            str(cfg_path),
            "--validate-only",
        ],
        env=clean_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_bad.returncode == 1
    assert "envinit:" in proc_bad.stderr
