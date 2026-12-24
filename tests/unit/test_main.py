"""Unit tests for log_sync.main."""

from __future__ import annotations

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

    lock1.acquire()
    try:
        lines = lock_path.read_text(encoding="utf-8").splitlines()
        assert len(lines) == 1
        assert lines[0] == str(os.getpid())
        with pytest.raises(LockAlreadyHeldError):
            lock2.acquire()
    finally:
        lock1.release()

    # Re-acquiring again truncates rather than appending
    lock2.acquire()
    try:
        lines_after = lock_path.read_text(encoding="utf-8").splitlines()
        assert len(lines_after) == 1
    finally:
        lock2.release()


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
                order.append(inv.argv[2])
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
            executed.append(inv.argv[3])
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
            if "/bad_ad/" in inv.argv[3]:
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
            ran.append(inv.argv[3])
            if "/local_bad/" in inv.argv[3] or "/local_bad_share2/" in inv.argv[3]:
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
            calls.append(inv.argv[3])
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
    sched._idle_since[cfg.targets[0].target_key] = time.time() - 7200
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


def test_manifest_appends_copied_s3_keys_across_runs(tmp_path: Path) -> None:
    """Appends each copied file's S3 key to pending/manifest.txt across runs, skipping empty copies."""
    cfg = make_app_config(
        s3_overrides={
            "bucket": "plant-raw-logs",
            "prefix": "temp/jabil",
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

    manifest_path = tmp_path / "logs" / "pending" / "manifest.txt"
    run_counter = 0

    class _Runner:
        def terminate_all_active(self, grace_sec: float = 5.0) -> None:
            pass

        def execute(self, inv, timeout_sec, missing_is_idle, shutdown_event):
            nonlocal run_counter
            run_counter += 1
            res = _ok_result("ok")
            if run_counter == 1:
                res.transferred_files = [
                    {"path": "BOARD_01/a.jpg"},
                    {"path": "/BOARD_01/b.xml"},
                ]
            elif run_counter == 2:
                # 0 files transferred: nothing appended
                res.files_transferred = 0
                res.transferred_files = []
            else:
                res.transferred_files = [{"path": "BOARD_02/c.jpg"}]
            return res

    audit = AuditLogger(tmp_path / "logs", "r1", 30, [])
    for _ in range(3):
        sched = SyncScheduler(cfg, _Runner(), audit, CircuitBreaker(), run_once=True)  # type: ignore[arg-type]
        assert sched.run() == EXIT_OK

    assert manifest_path.is_file()
    assert manifest_path.read_text(encoding="utf-8").splitlines() == [
        "temp/jabil/plant1/bay1/TOP/aoi/shared/per_board/BOARD_01/a.jpg",
        "temp/jabil/plant1/bay1/TOP/aoi/shared/per_board/BOARD_01/b.xml",
        "temp/jabil/plant1/bay1/TOP/aoi/shared/per_board/BOARD_02/c.jpg",
    ]


def test_scheduler_allows_same_target_name_across_top_and_bot(tmp_path: Path) -> None:
    """Two targets sharing name on TOP and BOT run independently with side-scoped prefixes."""
    cfg = make_app_config(
        s3_overrides={"bucket": "plant-raw-logs", "prefix": "temp/jabil"},
        targets=[
            make_target_dict(name="aoi", side="TOP", ip="10.10.1.11", smb_share="Logs"),
            make_target_dict(name="aoi", side="BOT", ip="10.10.1.12", smb_share="Logs"),
        ],
        tmp_path=tmp_path,
    )
    executed_dests: list[str] = []

    class _Runner:
        def terminate_all_active(self, grace_sec: float = 5.0) -> None:
            pass

        def execute(self, inv, timeout_sec, missing_is_idle, shutdown_event):
            executed_dests.append(inv.argv[3])
            res = _ok_result("ok")
            res.transferred_files = [{"path": "sample.log"}]
            return res

    audit = AuditLogger(tmp_path / "logs", "r_sides", 30, [])
    sched = SyncScheduler(cfg, _Runner(), audit, CircuitBreaker(), run_once=True)  # type: ignore[arg-type]
    assert sched.run() == EXIT_OK
    assert sorted(executed_dests) == [
        "dst:plant-raw-logs/temp/jabil/plant1/bay1/BOT/aoi/Logs/reports/output",
        "dst:plant-raw-logs/temp/jabil/plant1/bay1/TOP/aoi/Logs/reports/output",
    ]
    manifest_lines = sorted(
        (tmp_path / "logs" / "pending" / "manifest.txt").read_text(encoding="utf-8").splitlines()
    )
    assert manifest_lines == [
        "temp/jabil/plant1/bay1/BOT/aoi/Logs/reports/output/sample.log",
        "temp/jabil/plant1/bay1/TOP/aoi/Logs/reports/output/sample.log",
    ]


def test_dry_run_skips_pending_txt_files(tmp_path: Path) -> None:
    """--dry-run must not write pending/manifest.txt."""
    cfg = make_app_config(
        s3_overrides={
            "bucket": "plant-raw-logs",
            "prefix": "temp/jabil",
        },
        tmp_path=tmp_path,
    )

    class _Runner:
        def terminate_all_active(self, grace_sec: float = 5.0) -> None:
            pass

        def execute(self, inv, timeout_sec, missing_is_idle, shutdown_event):
            res = _ok_result("ok")
            res.transferred_files = [{"path": "dry.log"}]
            return res

    audit = AuditLogger(tmp_path / "logs", "r1", 30, [])
    sched = SyncScheduler(
        cfg, _Runner(), audit, CircuitBreaker(), dry_run=True, run_once=True  # type: ignore[arg-type]
    )
    assert sched.run() == EXIT_OK
    assert not (tmp_path / "logs" / "pending").exists()


def test_inflight_wal_created_before_rclone_and_recovered_on_crash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """WAL marker exists in logs/inflight/ during rclone, is deleted on manifest success, and recovers to RESCAN."""
    cfg = make_app_config(
        s3_overrides={"bucket": "plant-raw-logs", "prefix": "temp/jabil"},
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
    inflight_dir = tmp_path / "logs" / "inflight"
    manifest_path = tmp_path / "logs" / "pending" / "manifest.txt"
    observed_inflight: list[str] = []

    class _Runner:
        def terminate_all_active(self, grace_sec: float = 5.0) -> None:
            pass

        def execute(self, inv, timeout_sec, missing_is_idle, shutdown_event):
            markers = sorted(inflight_dir.glob("*.txt"))
            assert len(markers) == 1
            observed_inflight.append(markers[0].read_text(encoding="utf-8"))
            res = _ok_result("ok")
            res.transferred_files = [{"path": "BOARD_01/img.jpg"}]
            return res

    audit = AuditLogger(tmp_path / "logs", "r_wal", 30, [])
    sched = SyncScheduler(cfg, _Runner(), audit, CircuitBreaker(), run_once=True)  # type: ignore[arg-type]
    assert sched.run() == EXIT_OK
    assert observed_inflight == ["temp/jabil/plant1/bay1/TOP/aoi/shared/per_board\n"]
    assert list(inflight_dir.glob("*.txt")) == []
    assert manifest_path.read_text(encoding="utf-8").splitlines() == [
        "temp/jabil/plant1/bay1/TOP/aoi/shared/per_board/BOARD_01/img.jpg"
    ]

    # Simulate an abrupt SIGKILL/power-cut leftover marker in logs/inflight/
    crashed_marker = inflight_dir / "20261218T000000000000Z_TOP_aoi_deadbeef.txt"
    crashed_marker.write_text("temp/jabil/plant1/bay1/TOP/aoi/shared/per_board/2026/12/18\n", encoding="utf-8")

    # --dry-run must NOT consume leftover inflight crash markers
    class _NoopRunner:
        def terminate_all_active(self, grace_sec: float = 5.0) -> None:
            pass

        def execute(self, inv, timeout_sec, missing_is_idle, shutdown_event):
            return _ok_result("idle")

    sched_dry = SyncScheduler(
        cfg, _NoopRunner(), audit, CircuitBreaker(), dry_run=True, run_once=True  # type: ignore[arg-type]
    )
    assert sched_dry.run() == EXIT_OK
    assert crashed_marker.is_file()

    # Live startup recovery promotes leftover inflight marker into RESCAN line in manifest.txt
    sched_live = SyncScheduler(
        cfg, _NoopRunner(), audit, CircuitBreaker(), dry_run=False, run_once=True  # type: ignore[arg-type]
    )
    assert sched_live.run() == EXIT_OK
    assert list(inflight_dir.glob("*.txt")) == []
    assert manifest_path.read_text(encoding="utf-8").splitlines() == [
        "temp/jabil/plant1/bay1/TOP/aoi/shared/per_board/BOARD_01/img.jpg",
        "RESCAN temp/jabil/plant1/bay1/TOP/aoi/shared/per_board/2026/12/18",
    ]

    # If manifest append fails (OSError), inflight marker MUST be retained on disk
    sched_fail = SyncScheduler(cfg, _Runner(), audit, CircuitBreaker(), run_once=True)  # type: ignore[arg-type]
    monkeypatch.setattr(sched_fail, "_append_manifest_lines", lambda lines: False)
    assert sched_fail.run() == EXIT_OK
    assert len(list(inflight_dir.glob("*.txt"))) == 1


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

    from datetime import datetime
    from zoneinfo import ZoneInfo

    now_local = datetime.now(ZoneInfo("Asia/Kolkata"))
    csv_text = (logs_dir / f"audit-{now_local.strftime('%Y-%m-%d')}.csv").read_text(encoding="utf-8")
    jsonl_text = (logs_dir / "runs" / f"{now_local.strftime('%Y-%m-%d')}.jsonl").read_text(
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


def _parse_kv(path: Path) -> dict[str, int]:
    out: dict[str, int] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        k, v = line.split("=", 1)
        out[k] = int(v)
    return out


def test_heartbeat_writes_deadlines_and_tracks_audit_health(tmp_path: Path) -> None:
    """heartbeat.log tracks ts, worker overdue_at (with rollover), active_workers, and audit_ok."""
    cfg = make_app_config(
        global_overrides={"tick_interval_sec": 0.1},
        targets=[
            make_target_dict(
                name="rollover_hb",
                date_format="%Y-%m-%d",
                rollover_window_min=60,
                polling_interval_sec=300,
                min_age="90s",
                timeout_sec=180,
            )
        ],
        tmp_path=tmp_path,
    )
    hb_path = tmp_path / "logs" / "heartbeat.log"
    seen_during_worker: list[dict[str, int]] = []

    class _Runner:
        def terminate_all_active(self, grace_sec: float = 5.0) -> None:
            pass

        def execute(self, inv, timeout_sec, missing_is_idle, shutdown_event):
            # Force heartbeat write while worker is active to observe deadline
            sched._write_heartbeat(force=True)
            seen_during_worker.append(_parse_kv(hb_path))
            return _ok_result("ok")

    class _FailOnceAudit:
        def __init__(self) -> None:
            self.calls = 0

        def log_event(self, **kwargs) -> None:
            self.calls += 1
            if self.calls == 1:
                raise OSError("disk full")

    sched = SyncScheduler(
        cfg,
        _Runner(),  # type: ignore[arg-type]
        _FailOnceAudit(),  # type: ignore[arg-type]
        CircuitBreaker(),
        run_once=True,
    )
    from log_sync import main as main_mod

    orig_resolve = main_mod.resolve_folder_subpaths
    main_mod.resolve_folder_subpaths = lambda *a, **kw: ["2026-12-17", "2026-12-18"]
    try:
        assert sched.run() == EXIT_OK
    finally:
        main_mod.resolve_folder_subpaths = orig_resolve

    assert hb_path.is_file()

    # During worker execution across 2 rollover subpaths:
    # - subpath 1: active_workers == 1, audit_ok == 1, overdue_at reflects 2*(180+30)=420s
    # - subpath 2: audit_ok == 0 after subpath 1 audit write failed
    assert len(seen_during_worker) == 2
    assert seen_during_worker[0]["active_workers"] == 1
    assert seen_during_worker[0]["audit_ok"] == 1
    assert 410 <= (seen_during_worker[0]["overdue_at"] - seen_during_worker[0]["ts"]) <= 430
    assert seen_during_worker[1]["audit_ok"] == 0

    # After subpath 2 succeeded, audit_ok recovers to 1 and active_workers/overdue_at return to 0
    sched._write_heartbeat(force=True)
    after = _parse_kv(hb_path)
    assert after["active_workers"] == 0
    assert after["overdue_at"] == 0
    assert after["audit_ok"] == 1


def test_all_local_targets_quarantined_exits_circuit_breaker(tmp_path: Path) -> None:
    """Exits with EXIT_CIRCUIT_BREAKER when all enabled local-account targets are quarantined."""
    cfg = make_app_config(
        global_overrides={"tick_interval_sec": 0.1},
        targets=[
            make_target_dict(name="local_1", domain=None, ip="10.10.1.31", username="u1"),
            make_target_dict(name="local_2", domain=None, ip="10.10.1.32", username="u2"),
        ],
        tmp_path=tmp_path,
    )

    class _LockoutRunner:
        def terminate_all_active(self, grace_sec: float = 5.0) -> None:
            pass

        def execute(self, inv, timeout_sec, missing_is_idle, shutdown_event):
            return _ok_result("lockout", lockout_match="0xc000006d")

    audit = AuditLogger(tmp_path / "logs", "r_quar", 30, [])
    sched = SyncScheduler(
        cfg,
        _LockoutRunner(),  # type: ignore[arg-type]
        audit,
        CircuitBreaker(),
        run_once=False,
    )
    assert sched.run() == EXIT_CIRCUIT_BREAKER


def test_healthcheck_bash_script_lifecycle_and_recovery(tmp_path: Path) -> None:
    """Native systemd healthcheck gates on active state, counts 3 fails, and triggers SIGKILL."""
    import signal

    script = (
        Path(__file__).resolve().parents[2]
        / "deploy"
        / "smb-s3-log-sync-healthcheck.sh"
    )
    if shutil.which("bash") is None:
        pytest.skip("bash not available")

    app_dir = tmp_path / "app"
    logs_dir = app_dir / "logs"
    logs_dir.mkdir(parents=True)
    state_dir = tmp_path / "state"
    hc_log = tmp_path / "hc.log"
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    systemctl_calls = tmp_path / "systemctl_calls.log"
    svc_state_file = tmp_path / "svc_state"
    svc_state_file.write_text("active", encoding="utf-8")

    sleep_proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        (bin_dir / "systemctl").write_text(
            "#!/usr/bin/env bash\n"
            f"echo \"$*\" >> {repr(str(systemctl_calls))}\n"
            f"if [[ \"$1\" == is-active ]]; then cat {repr(str(svc_state_file))}; exit 0; fi\n"
            f"if [[ \"$1\" == show ]]; then echo {sleep_proc.pid}; exit 0; fi\n"
            "if [[ \"$1\" == kill ]]; then exit 0; fi\n"
            "exit 0\n",
            encoding="utf-8",
        )
        (bin_dir / "systemctl").chmod(0o755)
        # Stub logger as noop so test doesn't emit to host syslog
        (bin_dir / "logger").write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
        (bin_dir / "logger").chmod(0o755)

        env = {
            **os.environ,
            "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}",
            "APP_DIR": str(app_dir),
            "STATE_DIR": str(state_dir),
            "HEALTHCHECK_LOG": str(hc_log),
            "START_GRACE_SEC": "0",
            "MAX_FAILS": "3",
            "MAX_HEARTBEAT_AGE_SEC": "30",
        }

        hb = logs_dir / "heartbeat.log"
        now_ts = int(time.time())
        hb.write_text(
            f"ts={now_ts}\noverdue_at=0\naudit_ok=1\nactive_workers=0\n",
            encoding="utf-8",
        )

        # 1. Healthy pass -> fail_count == 0
        res_ok = subprocess.run(["bash", str(script)], env=env, capture_output=True, text=True, check=False)
        assert res_ok.returncode == 0, res_ok.stderr
        assert (state_dir / "fail_count").read_text(encoding="utf-8").strip() == "0"

        # 2. Stale heartbeat -> 3 runs trigger systemctl kill --kill-who=all -s SIGKILL
        hb.write_text(
            f"ts={now_ts - 120}\noverdue_at=0\naudit_ok=1\nactive_workers=0\n",
            encoding="utf-8",
        )
        for expected_fails in ("1", "2"):
            r = subprocess.run(["bash", str(script)], env=env, capture_output=True, text=True, check=False)
            assert r.returncode == 0
            assert (state_dir / "fail_count").read_text(encoding="utf-8").strip() == expected_fails

        r3 = subprocess.run(["bash", str(script)], env=env, capture_output=True, text=True, check=False)
        assert r3.returncode == 0
        assert (state_dir / "fail_count").read_text(encoding="utf-8").strip() == "0"
        assert "kill --kill-who=all -s SIGKILL smb-s3-log-sync.service" in systemctl_calls.read_text(
            encoding="utf-8"
        )

        # 3. Inactive service resets fails and does not kill
        svc_state_file.write_text("inactive", encoding="utf-8")
        r_inact = subprocess.run(["bash", str(script)], env=env, capture_output=True, text=True, check=False)
        assert r_inact.returncode == 0
        assert (state_dir / "fail_count").read_text(encoding="utf-8").strip() == "0"

        # 4. Stopped main process (SIGSTOP / T state) is detected as unhealthy
        svc_state_file.write_text("active", encoding="utf-8")
        hb.write_text(
            f"ts={int(time.time())}\noverdue_at=0\naudit_ok=1\nactive_workers=0\n",
            encoding="utf-8",
        )
        sleep_proc.send_signal(signal.SIGSTOP)
        r_stopped = subprocess.run(["bash", str(script)], env=env, capture_output=True, text=True, check=False)
        assert r_stopped.returncode == 0
        assert (state_dir / "fail_count").read_text(encoding="utf-8").strip() == "1"
        assert "main_process_stopped" in hc_log.read_text(encoding="utf-8")
    finally:
        sleep_proc.kill()
        sleep_proc.wait(timeout=5)


def test_scheduler_triggers_daily_log_rotation(tmp_path: Path) -> None:
    """SyncScheduler rotates prior-day logs into a zip archive and creates today's files on startup."""
    import zipfile
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo

    logs_dir = tmp_path / "logs"
    runs_dir = logs_dir / "runs"
    runs_dir.mkdir(parents=True)

    cfg = make_app_config(
        global_overrides={"log_dir": str(logs_dir), "log_retention_days": 30},
        targets=[make_target_dict(name="t1")],
        tmp_path=tmp_path,
    )
    tz = ZoneInfo(cfg.global_.timezone)
    today_date = datetime.now(tz).date()
    yday_str = (today_date - timedelta(days=1)).strftime("%Y-%m-%d")
    today_str = today_date.strftime("%Y-%m-%d")

    class _Runner:
        def terminate_all_active(self, grace_sec: float = 5.0) -> None:
            pass

        def execute(self, inv, timeout_sec, missing_is_idle, shutdown_event):
            return _ok_result("ok")

    audit = AuditLogger(logs_dir, "r_rot", 30, [], tz_name=cfg.global_.timezone)

    # Simulate yesterday's unarchived logs present when SyncScheduler starts its loop
    yday_csv = logs_dir / f"audit-{yday_str}.csv"
    yday_jsonl = runs_dir / f"{yday_str}.jsonl"
    yday_csv.write_text(f"timestamp_utc,run_id\n{yday_str}T00:00:00Z,old\n", encoding="utf-8")
    yday_jsonl.write_text('{"run_id": "old"}\n', encoding="utf-8")

    sched = SyncScheduler(cfg, _Runner(), audit, CircuitBreaker(), run_once=True)  # type: ignore[arg-type]
    assert sched.run() == EXIT_OK

    zip_path = logs_dir / f"audit-{yday_str}.zip"
    assert zip_path.is_file()
    assert not yday_csv.exists()
    assert not yday_jsonl.exists()
    with zipfile.ZipFile(zip_path, "r") as zf:
        assert sorted(zf.namelist()) == [f"{yday_str}.jsonl", f"audit-{yday_str}.csv"]

    assert (logs_dir / f"audit-{today_str}.csv").is_file()
    assert (runs_dir / f"{today_str}.jsonl").is_file()


def test_scheduler_skips_non_overlapping_rollover_subpath(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """At 00:35 IST with max_age=20m, yesterday's rollover subpath is skipped before inflight marker or rclone."""
    from datetime import datetime as real_datetime
    from datetime import timezone
    from zoneinfo import ZoneInfo

    import log_sync.main as main_mod

    ist = ZoneInfo("Asia/Kolkata")
    fixed_utc = real_datetime(2026, 12, 22, 0, 35, 0, tzinfo=ist).astimezone(timezone.utc)

    class _FrozenDatetime(real_datetime):
        @classmethod
        def now(cls, tz=None):  # type: ignore[override]
            return fixed_utc if tz is None else fixed_utc.astimezone(tz)

    monkeypatch.setattr(main_mod, "datetime", _FrozenDatetime)

    cfg = make_app_config(
        targets=[
            make_target_dict(
                name="aoi_roll",
                smb_share="shared",
                smb_subpath="per_board",
                date_format="%Y/%m/%d",
                rollover_window_min=60,
                polling_interval_sec=300,
                max_age="20m",
                min_age="90s",
                timeout_sec=180,
                max_depth=2,
                subfolder_prefixes=["mA"],
                subfolder_date_format="%Y-%m-%d-%H-%M",
            )
        ],
        tmp_path=tmp_path,
    )

    executed_sources: list[str] = []
    inflight_dir = tmp_path / "logs" / "inflight"
    seen_inflight_during_runs: list[list[str]] = []

    class _Runner:
        def terminate_all_active(self, grace_sec: float = 5.0) -> None:
            pass

        def execute(self, inv, timeout_sec, missing_is_idle, shutdown_event):
            executed_sources.append(inv.argv[2])
            seen_inflight_during_runs.append(
                [p.read_text(encoding="utf-8").strip() for p in inflight_dir.glob("*.txt")]
            )
            return _ok_result("ok")

    audit = AuditLogger(tmp_path / "logs", "r_roll", 30, [])
    sched = SyncScheduler(cfg, _Runner(), audit, CircuitBreaker(), run_once=True)  # type: ignore[arg-type]
    assert sched.run() == EXIT_OK

    assert executed_sources == ["src:shared/per_board/2026/12/22"]
    assert seen_inflight_during_runs == [
        ["production/line1/plant1/bay1/TOP/aoi_roll/shared/per_board/2026/12/22"]
    ]
    assert list(inflight_dir.glob("*.txt")) == []


def test_scheduler_all_subpaths_skipped_does_not_verify_cred_or_poison_idle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When every subpath is skipped locally (00:01 with min_age=5m), _verified_creds and _idle_since stay untouched."""
    from datetime import datetime as real_datetime
    from datetime import timezone
    from zoneinfo import ZoneInfo

    import log_sync.main as main_mod

    ist = ZoneInfo("Asia/Kolkata")
    fixed_utc = real_datetime(2026, 12, 23, 0, 1, 0, tzinfo=ist).astimezone(timezone.utc)

    class _FrozenDatetime(real_datetime):
        @classmethod
        def now(cls, tz=None):  # type: ignore[override]
            return fixed_utc if tz is None else fixed_utc.astimezone(tz)

    monkeypatch.setattr(main_mod, "datetime", _FrozenDatetime)

    cfg = make_app_config(
        targets=[
            make_target_dict(
                name="aoi_midnight",
                smb_share="shared",
                smb_subpath="per_board",
                date_format="%Y-%m-%d",
                rollover_window_min=0,
                polling_interval_sec=300,
                max_age="20m",
                min_age="5m",
                timeout_sec=180,
                max_depth=2,
                subfolder_prefixes=["mA"],
                subfolder_date_format="%Y-%m-%d-%H-%M-%S",
            )
        ],
        tmp_path=tmp_path,
    )

    calls = 0

    class _Runner:
        def terminate_all_active(self, grace_sec: float = 5.0) -> None:
            pass

        def execute(self, inv, timeout_sec, missing_is_idle, shutdown_event):
            nonlocal calls
            calls += 1
            return _ok_result("ok")

    audit = AuditLogger(tmp_path / "logs", "r_skip", 30, [])
    sched = SyncScheduler(cfg, _Runner(), audit, CircuitBreaker(), run_once=True)  # type: ignore[arg-type]
    assert sched.run() == EXIT_OK

    t = cfg.targets[0]
    assert calls == 0
    assert t.credential_key not in sched._verified_creds
    assert t.credential_key not in sched._in_flight_unverified_creds
    assert t.target_key not in sched._idle_since
    assert t.target_key in sched._completed_once


def test_clock_skew_pauses_rate_limits_isolates_and_recovers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Covers ahead pause, audit JSONL, rate-limit, per-IP isolation, recovery, fail-open, disabled, and behind warning."""
    import json
    import log_sync.main as main_mod

    # 1. Ahead > threshold pauses target cleanly without touching creds, idle, inflight, or breaker
    monkeypatch.setattr(main_mod, "probe_smb_clock_skew", lambda ip, port, timeout_sec=5.0: 150.0)
    cfg = make_app_config(
        global_overrides={"max_clock_ahead_sec": 60},
        targets=[make_target_dict(name="win_a", ip="10.10.1.11", domain="FACTORY")],
        tmp_path=tmp_path,
    )
    calls = 0

    class _Runner:
        def terminate_all_active(self, grace_sec: float = 5.0) -> None:
            pass

        def execute(self, inv, timeout_sec, missing_is_idle, shutdown_event):
            nonlocal calls
            calls += 1
            return _ok_result("ok")

    breaker = CircuitBreaker()
    audit = AuditLogger(tmp_path / "logs", "r_skew", 30, [])
    sched = SyncScheduler(cfg, _Runner(), audit, breaker, run_once=True)  # type: ignore[arg-type]
    assert sched.run() == EXIT_OK
    t = cfg.targets[0]
    assert calls == 0
    assert not (tmp_path / "logs" / "inflight").exists() or list((tmp_path / "logs" / "inflight").glob("*.txt")) == []
    assert not (tmp_path / "logs" / "pending" / "manifest.txt").exists()
    assert t.credential_key not in sched._verified_creds
    assert t.target_key not in sched._idle_since
    assert not breaker.is_tripped()
    assert not breaker.is_quarantined(t)

    err1 = capsys.readouterr().err
    assert "ERROR:" in err1 and "+150.00s ahead" in err1

    jsonl_files = sorted((tmp_path / "logs" / "runs").glob("*.jsonl"))
    assert len(jsonl_files) == 1
    records = [json.loads(line) for line in jsonl_files[0].read_text(encoding="utf-8").splitlines()]
    assert len(records) == 1
    assert records[0]["status"] == "clock_skew"
    assert records[0]["argv_redacted"] == []
    assert records[0]["files_transferred"] == 0
    assert records[0]["bytes_transferred"] == 0
    assert records[0]["errors"] == 1

    # 2. Rate-limiting: second skewed cycle within 1h emits no ERROR; >1h emits a second ERROR
    sched._execute_target(t)
    assert "ERROR:" not in capsys.readouterr().err
    sched._clock_skew_ips[t.ip] = (150.0, time.time() - 3601)
    sched._execute_target(t)
    assert "ERROR:" in capsys.readouterr().err

    # 3. Auto-recovery: cycle returning +5.0 resumes syncing and prints INFO recovery message
    monkeypatch.setattr(main_mod, "probe_smb_clock_skew", lambda ip, port, timeout_sec=5.0: 5.0)
    sched._execute_target(t)
    out_rec = capsys.readouterr().out
    assert "INFO:" in out_rec and "recovered" in out_rec
    assert calls == 1
    assert t.ip not in sched._clock_skew_ips

    # 4. Per-IP isolation for shared AD credentials
    tmp_iso = tmp_path / "iso"
    cfg_iso = make_app_config(
        global_overrides={"max_clock_ahead_sec": 60, "max_concurrent_targets": 2},
        targets=[
            make_target_dict(name="ad_a", ip="10.10.1.21", domain="FACTORY", username="svc"),
            make_target_dict(name="ad_b", ip="10.10.1.22", domain="FACTORY", username="svc"),
        ],
        tmp_path=tmp_iso,
    )
    executed_ips: list[str] = []

    class _IsoRunner:
        def terminate_all_active(self, grace_sec: float = 5.0) -> None:
            pass

        def execute(self, inv, timeout_sec, missing_is_idle, shutdown_event):
            executed_ips.append(inv.env["RCLONE_CONFIG_SRC_HOST"])
            return _ok_result("ok")

    monkeypatch.setattr(
        main_mod,
        "probe_smb_clock_skew",
        lambda ip, port, timeout_sec=5.0: 150.0 if ip == "10.10.1.21" else 2.0,
    )
    b_iso = CircuitBreaker()
    a_iso = AuditLogger(tmp_iso / "logs", "r_iso", 30, [])
    s_iso = SyncScheduler(cfg_iso, _IsoRunner(), a_iso, b_iso, run_once=True)  # type: ignore[arg-type]
    assert s_iso.run() == EXIT_OK
    assert executed_ips == ["10.10.1.22"]
    assert not b_iso.is_tripped()
    assert cfg_iso.targets[1].credential_key in s_iso._verified_creds

    # 5. Fail-open: probe returning None still calls runner.execute
    calls_none = 0

    class _NoneRunner:
        def terminate_all_active(self, grace_sec: float = 5.0) -> None:
            pass

        def execute(self, inv, timeout_sec, missing_is_idle, shutdown_event):
            nonlocal calls_none
            calls_none += 1
            return _ok_result("ok")

    monkeypatch.setattr(main_mod, "probe_smb_clock_skew", lambda ip, port, timeout_sec=5.0: None)
    s_none = SyncScheduler(cfg, _NoneRunner(), audit, CircuitBreaker(), run_once=True)  # type: ignore[arg-type]
    assert s_none.run() == EXIT_OK
    assert calls_none == 1

    # 6. Disabled (max_clock_ahead_sec=0): probe is never called
    probe_called = False

    def _boom_probe(ip, port, timeout_sec=5.0):
        nonlocal probe_called
        probe_called = True
        return 999.0

    monkeypatch.setattr(main_mod, "probe_smb_clock_skew", _boom_probe)
    cfg_off = make_app_config(
        global_overrides={"max_clock_ahead_sec": 0},
        targets=[make_target_dict(name="win_off", ip="10.10.1.30")],
        tmp_path=tmp_path / "off",
    )
    s_off = SyncScheduler(cfg_off, _NoneRunner(), audit, CircuitBreaker(), run_once=True)  # type: ignore[arg-type]
    assert s_off.run() == EXIT_OK
    assert not probe_called

    # 7. Behind-clock warning on subfolder_date_format target still calls runner.execute
    calls_behind = 0

    class _BehindRunner:
        def terminate_all_active(self, grace_sec: float = 5.0) -> None:
            pass

        def execute(self, inv, timeout_sec, missing_is_idle, shutdown_event):
            nonlocal calls_behind
            calls_behind += 1
            return _ok_result("ok")

    monkeypatch.setattr(main_mod, "probe_smb_clock_skew", lambda ip, port, timeout_sec=5.0: -150.0)
    cfg_behind = make_app_config(
        global_overrides={"max_clock_ahead_sec": 60},
        targets=[
            make_target_dict(
                name="win_behind",
                ip="10.10.1.40",
                max_depth=2,
                subfolder_date_format="%Y-%m-%d-%H-%M",
            )
        ],
        tmp_path=tmp_path / "behind",
    )
    capsys.readouterr()
    s_behind = SyncScheduler(cfg_behind, _BehindRunner(), audit, CircuitBreaker(), run_once=True)  # type: ignore[arg-type]
    assert s_behind.run() == EXIT_OK
    assert calls_behind == 1
    assert "WARNING:" in capsys.readouterr().err
