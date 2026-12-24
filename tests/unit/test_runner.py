"""Unit tests for log_sync.runner."""

from __future__ import annotations

import json
import os
import sys
import threading
import time
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import pytest

from log_sync.config import FORBIDDEN_RCLONE_VERBS, GlobalConfig, S3Config, TargetConfig
from log_sync.runner import (
    CircuitBreaker,
    RcloneInvocation,
    SubprocessRunner,
    build_copy_invocation,
    detect_lockout_error,
    probe_smb_clock_skew,
    resolve_folder_subpaths,
    resolve_subfolder_filters,
)
from tests.conftest import make_global_dict, make_s3_dict, make_target_dict


def _make_python_invocation(code: str) -> RcloneInvocation:
    """Create a synthetic RcloneInvocation running inline Python."""
    return RcloneInvocation(
        argv=[sys.executable, "-c", code],
        env=dict(os.environ),
        max_age="24h",
        min_age=None,
        daily_append=False,
    )


def test_resolve_folder_subpaths_branchless() -> None:
    """Folder resolution respects timezone, rollover window, and month boundaries."""
    t_static = TargetConfig.model_validate(make_target_dict(date_format=None))
    assert (
        resolve_folder_subpaths(
            t_static, datetime(2026, 12, 15, 20, 0, tzinfo=timezone.utc), "Asia/Kolkata"
        )
        == [None]
    )

    t_daily = TargetConfig.model_validate(
        make_target_dict(
            date_format="%Y-%m-%d",
            rollover_window_min=60,
            polling_interval_sec=300,
            min_age="90s",
            timeout_sec=180,
        )
    )
    # 2026-12-15T20:00:00Z == 2026-12-16 01:30:00+05:30 (IST)
    assert (
        resolve_folder_subpaths(
            t_daily, datetime(2026, 12, 15, 20, 0, tzinfo=timezone.utc), "Asia/Kolkata"
        )
        == ["2026-12-16"]
    )

    ist = ZoneInfo("Asia/Kolkata")
    dt_0010 = datetime(2026, 12, 16, 0, 10, tzinfo=ist).astimezone(timezone.utc)
    assert resolve_folder_subpaths(t_daily, dt_0010, "Asia/Kolkata") == [
        "2026-12-15",
        "2026-12-16",
    ]

    dt_0105 = datetime(2026, 12, 16, 1, 5, tzinfo=ist).astimezone(timezone.utc)
    assert resolve_folder_subpaths(t_daily, dt_0105, "Asia/Kolkata") == ["2026-12-16"]

    t_no_rollover = TargetConfig.model_validate(
        make_target_dict(date_format="%Y-%m-%d", rollover_window_min=0)
    )
    dt_0001 = datetime(2026, 12, 16, 0, 1, tzinfo=ist).astimezone(timezone.utc)
    assert resolve_folder_subpaths(t_no_rollover, dt_0001, "Asia/Kolkata") == [
        "2026-12-16"
    ]

    t_monthly = TargetConfig.model_validate(
        make_target_dict(
            date_format="%y/%m",
            rollover_window_min=90,
            polling_interval_sec=300,
            min_age="90s",
            timeout_sec=180,
        )
    )
    dt_jan1 = datetime(2026, 1, 1, 0, 10, tzinfo=ist).astimezone(timezone.utc)
    assert resolve_folder_subpaths(t_monthly, dt_jan1, "Asia/Kolkata") == [
        "25/12",
        "26/01",
    ]


def test_mode_aware_command_and_env_builder() -> None:
    """Emits exact flags and env vars per daily_append and max_depth mode."""
    g = GlobalConfig.model_validate(make_global_dict())
    s3 = S3Config.model_validate(
        make_s3_dict(endpoint="http://minio.local:9000", provider="Minio")
    )

    # Mode A: daily_append=True
    t_append = TargetConfig.model_validate(
        make_target_dict(
            name="pnp_02",
            daily_append=True,
            min_age=None,
            max_depth=1,
            exclude_patterns=["temp/"],
            file_extensions=["txt", "log"],
            password_obscured="OBSCURED_PW_123",
        )
    )
    inv_a = build_copy_invocation(
        global_cfg=g,
        target=t_append,
        s3_cfg=s3,
        resolved_subpath="2026-12-16",
        dry_run=False,
        base_env={"PATH": "/usr/bin", "AWS_ACCESS_KEY_ID": "AKIA_TEST"},
    )
    argv_a = inv_a.argv
    assert argv_a[1] == "copy"
    assert not any(v in argv_a for v in FORBIDDEN_RCLONE_VERBS)
    assert "--include" not in argv_a and "--exclude" not in argv_a
    assert "--stats" in argv_a and argv_a[argv_a.index("--stats") + 1] == "24h"
    assert "--stats-one-line" in argv_a
    assert argv_a[argv_a.index("--stats-log-level") + 1] == "NOTICE"
    assert argv_a[argv_a.index("--config") + 1] == os.devnull
    assert argv_a[argv_a.index("--retries") + 1] == "1"
    assert argv_a[argv_a.index("--low-level-retries") + 1] == "1"
    assert "--no-traverse" in argv_a
    assert argv_a[argv_a.index("--s3-upload-cutoff") + 1] == "0"
    assert "--ignore-size" in argv_a
    assert "--update" not in argv_a
    assert "--use-server-modtime" not in argv_a
    assert "--fast-list" not in argv_a
    assert "--min-age" not in argv_a
    assert "/plant1/bay1/TOP/pnp_02/" in argv_a[3]
    assert "OBSCURED_PW_123" not in " ".join(argv_a)

    # Check exact --filter order
    filters = [argv_a[i + 1] for i, tok in enumerate(argv_a) if tok == "--filter"]
    assert filters == ["- temp/", "+ *.txt", "+ *.log", "- *"]

    # Check env vars
    assert inv_a.env["RCLONE_CONFIG_SRC_PASS"] == "OBSCURED_PW_123"
    assert inv_a.env["RCLONE_CONFIG_SRC_PORT"] == "445"
    assert inv_a.env["RCLONE_CONFIG_SRC_IDLE_TIMEOUT"] == "60s"
    assert inv_a.env["RCLONE_CONFIG_DST_NO_CHECK_BUCKET"] == "true"
    assert inv_a.env["RCLONE_CONFIG_DST_FORCE_PATH_STYLE"] == "true"
    assert inv_a.env["AWS_EC2_METADATA_DISABLED"] == "true"
    assert inv_a.env["HOME"] == "/tmp"
    assert inv_a.env["XDG_CACHE_HOME"] == "/tmp/rclone-cache"
    assert inv_a.env["XDG_CONFIG_HOME"] == "/tmp/rclone-config"
    assert inv_a.env["RCLONE_TEMP_DIR"] == "/tmp"

    # Mode B1: daily_append=False, max_depth=1 => omits --fast-list & enables AWS CLI SDK config when keys omitted
    t_flat = TargetConfig.model_validate(make_target_dict(daily_append=False, max_depth=1))
    inv_b1 = build_copy_invocation(
        global_cfg=g,
        target=t_flat,
        s3_cfg=s3,
        resolved_subpath=None,
        dry_run=False,
        base_env={
            "AWS_PROFILE": "factory",
            "AWS_SHARED_CREDENTIALS_FILE": "/tmp/.aws/credentials",
            "AWS_CONFIG_FILE": "/tmp/.aws/config",
        },
    )
    assert "--no-traverse" not in inv_b1.argv
    assert "--update" in inv_b1.argv and "--use-server-modtime" in inv_b1.argv
    assert "--fast-list" not in inv_b1.argv
    assert inv_b1.env["AWS_PROFILE"] == "factory"
    assert inv_b1.env["AWS_SHARED_CREDENTIALS_FILE"] == "/tmp/.aws/credentials"
    assert inv_b1.env["AWS_CONFIG_FILE"] == "/tmp/.aws/config"
    assert inv_b1.env["AWS_SDK_LOAD_CONFIG"] == "true"

    # Mode B2: daily_append=False, max_depth=2 => includes --fast-list
    t_nested = TargetConfig.model_validate(
        make_target_dict(daily_append=False, max_depth=2)
    )
    inv_b2 = build_copy_invocation(
        global_cfg=g, target=t_nested, s3_cfg=s3, resolved_subpath=None, dry_run=False, base_env={}
    )
    assert "--fast-list" in inv_b2.argv


def test_lockout_detection_and_circuit_breaker() -> None:
    """Detects real SMB lockouts while resisting filename and S3 false positives."""
    for sample in (
        "SMB error: 0xc0000234",
        "session setup failed: 0xc000006d",
        "STATUS_ACCOUNT_LOCKED_OUT",
        "NT_STATUS_LOGON_FAILURE",
        "Failed to create file system for \"src:shared/a\": The attempted logon is invalid. This is either due to a bad username or authentication information.",
        "The referenced account is currently locked out and may not be logged on to.",
        "The referenced account is currently disabled and may not be logged on to.",
        "The user account password has expired.",
    ):
        assert detect_lockout_error(sample, is_error_level=True) is not None

    # False-positive resistance
    assert detect_lockout_error("authentication_failed_2026.log", is_error_level=False) is None
    assert detect_lockout_error("dst: S3 AccessDenied: logon failure", is_error_level=True) is None
    assert (
        detect_lockout_error("S3 SignatureDoesNotMatch authentication failed", is_error_level=True)
        is None
    )

    # Credential-scoped breaker: local vs AD domain
    breaker = CircuitBreaker()
    local_target = TargetConfig.model_validate(
        make_target_dict(name="local_pc", domain=None, ip="10.10.1.50")
    )
    other_local = TargetConfig.model_validate(
        make_target_dict(name="other_pc", domain=None, ip="10.10.1.51")
    )
    domain_target = TargetConfig.model_validate(
        make_target_dict(name="ad_pc", domain="FACTORY", ip="10.10.1.11")
    )

    assert breaker.trip(local_target, "0xc000006d") is False
    assert breaker.is_tripped() is False
    assert breaker.is_quarantined(local_target) is True
    assert breaker.is_quarantined(other_local) is False

    assert breaker.trip(domain_target, "0xc0000234") is True
    assert breaker.is_tripped() is True


def test_json_stats_warning_filter_and_filename_safety() -> None:
    """Parses JSON stats, ignores NOTICE warnings, and excludes object filenames from lockout."""
    script = """
import json, sys
print(json.dumps({"level": "warning", "msg": "Transferred: 2 / 2, 100%", "stats": {"transfers": 2, "bytes": 4096, "errors": 0}}), file=sys.stderr)
print(json.dumps({"level": "info", "msg": "Copied (new)", "object": "authentication_failed_2026.log"}), file=sys.stderr)
print(json.dumps({"level": "error", "msg": "Copied (new)", "object": "logon failure.txt"}), file=sys.stderr)
"""
    # Wait: if an error-level line has object="logon failure.txt" and msg="Copied (new)", lockout must NOT trigger!
    # Also test normal ok run without error line:
    script_ok = """
import json, sys
print(json.dumps({"level": "warning", "msg": "Stats line", "stats": {"transfers": 2, "bytes": 4096, "errors": 0}}), file=sys.stderr)
print(json.dumps({"level": "info", "msg": "Copied (new)", "object": "authentication_failed_2026.log"}), file=sys.stderr)
"""
    runner = SubprocessRunner()
    res = runner.execute(
        _make_python_invocation(script_ok),
        timeout_sec=10,
        missing_is_idle=False,
        shutdown_event=threading.Event(),
    )
    assert res.status == "ok"
    assert res.files_transferred == 2
    assert res.bytes_transferred == 4096
    assert res.errors == 0
    assert res.error_summary == ""

    # Error line with lockout words ONLY in "object" filename must not trigger lockout
    script_filename_in_err = """
import json, sys
print(json.dumps({"level": "error", "msg": "Failed to copy: io timeout", "object": "STATUS_ACCOUNT_LOCKED_OUT_logon failure.txt"}), file=sys.stderr)
sys.exit(1)
"""
    res_err = runner.execute(
        _make_python_invocation(script_filename_in_err),
        timeout_sec=10,
        missing_is_idle=False,
        shutdown_event=threading.Event(),
    )
    assert res_err.status == "error"
    assert res_err.lockout_match is None


def test_strict_missing_dir_classification() -> None:
    """Exit code 3 is idle only when missing_is_idle=True and no non-missing errors occurred."""
    runner = SubprocessRunner()
    ev = threading.Event()

    missing_only = """
import json, sys
print(json.dumps({"level": "error", "msg": "directory not found", "stats": {"transfers": 0, "bytes": 0, "errors": 1}}), file=sys.stderr)
sys.exit(3)
"""
    res_idle = runner.execute(
        _make_python_invocation(missing_only),
        timeout_sec=10,
        missing_is_idle=True,
        shutdown_event=ev,
    )
    assert res_idle.status == "idle"
    assert res_idle.errors == 0
    assert res_idle.error_summary == ""

    res_static_err = runner.execute(
        _make_python_invocation(missing_only),
        timeout_sec=10,
        missing_is_idle=False,
        shutdown_event=ev,
    )
    assert res_static_err.status == "error"
    assert res_static_err.errors == 1

    mixed_err = """
import json, sys
print(json.dumps({"level": "error", "msg": "doesn't exist"}), file=sys.stderr)
print(json.dumps({"level": "error", "msg": "AccessDenied on S3 PutObject", "stats": {"transfers": 0, "bytes": 0, "errors": 2}}), file=sys.stderr)
sys.exit(3)
"""
    res_mixed = runner.execute(
        _make_python_invocation(mixed_err),
        timeout_sec=10,
        missing_is_idle=True,
        shutdown_event=ev,
    )
    assert res_mixed.status == "error"
    assert res_mixed.errors == 2


def test_pipe_deadlock_256kb_stderr() -> None:
    """Child writing >256 KB to stderr finishes quickly without OS pipe deadlock."""
    script = """
import json, sys
line = json.dumps({"level": "info", "msg": "x" * 200})
for _ in range(1300):
    print(line, file=sys.stderr)
print(json.dumps({"level": "warning", "msg": "done", "stats": {"transfers": 1, "bytes": 100, "errors": 0}}), file=sys.stderr)
"""
    runner = SubprocessRunner()
    t0 = time.monotonic()
    res = runner.execute(
        _make_python_invocation(script),
        timeout_sec=10,
        missing_is_idle=False,
        shutdown_event=threading.Event(),
    )
    elapsed = time.monotonic() - t0
    assert elapsed < 2.0
    assert res.status == "ok"
    assert res.files_transferred == 1


def test_live_lockout_kill() -> None:
    """Child emitting STATUS_ACCOUNT_LOCKED_OUT then sleeping is killed immediately."""
    script = """
import json, sys, time
print(json.dumps({"level": "error", "msg": "SMB session error: STATUS_ACCOUNT_LOCKED_OUT"}), file=sys.stderr, flush=True)
time.sleep(30)
"""
    runner = SubprocessRunner()
    t0 = time.monotonic()
    res = runner.execute(
        _make_python_invocation(script),
        timeout_sec=30,
        missing_is_idle=False,
        shutdown_event=threading.Event(),
    )
    elapsed = time.monotonic() - t0
    assert elapsed < 3.0
    assert res.status == "lockout"
    assert res.lockout_match is not None


def test_timeout_cancel_and_nonblocking_terminate(tmp_path) -> None:
    """Timeout kills PGID, shutdown cancels mid-run, and terminate_all_active does not block finally."""
    runner = SubprocessRunner()
    pid_file = tmp_path / "child.pid"
    sleep_script = f"""
import os, pathlib, time
pathlib.Path({str(pid_file)!r}).write_text(str(os.getpid()))
time.sleep(30)
"""
    # 1. Hard timeout
    res_to = runner.execute(
        _make_python_invocation(sleep_script),
        timeout_sec=1,
        missing_is_idle=False,
        shutdown_event=threading.Event(),
    )
    assert res_to.status == "timeout"
    child_pid = int(pid_file.read_text())
    with pytest.raises(ProcessLookupError):
        os.killpg(child_pid, 0)

    # 2. Shutdown cancel
    shutdown_ev = threading.Event()
    timer = threading.Timer(0.4, shutdown_ev.set)
    timer.start()
    try:
        res_cancel = runner.execute(
            _make_python_invocation("import time; time.sleep(30)"),
            timeout_sec=15,
            missing_is_idle=False,
            shutdown_event=shutdown_ev,
        )
    finally:
        timer.cancel()
    assert res_cancel.status == "cancelled"

    # 3. Non-blocking terminate_all_active
    ev2 = threading.Event()
    result_holder: list[str] = []

    def _worker() -> None:
        r = runner.execute(
            _make_python_invocation("import time; time.sleep(30)"),
            timeout_sec=30,
            missing_is_idle=False,
            shutdown_event=ev2,
        )
        result_holder.append(r.status)

    t = threading.Thread(target=_worker)
    t.start()
    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline:
        with runner._lock:
            if runner._active_pgids:
                break
        time.sleep(0.05)
    assert runner._active_pgids
    ev2.set()
    runner.terminate_all_active(grace_sec=0.5)
    t.join(timeout=3.0)
    assert not t.is_alive()
    assert result_holder == ["cancelled"]


def test_runner_captures_transferred_files_from_json_log() -> None:
    """Captures copied object paths, sizes, and timestamps from rclone JSON info logs."""
    code = (
        "import sys, json\n"
        "for rec in [\n"
        "    {'level':'info','msg':'Copied (new)','size':12,'object':'2026/12/17/b1/a.xml','time':'2026-12-17T09:00:00Z'},\n"
        "    {'level':'info','msg':'Copied (replaced existing)','size':24,'object':'2026/12/17/b1/b.csv','time':'2026-12-17T09:00:01Z'},\n"
        "    {'level':'info','msg':'Unchanged skipping','object':'2026/12/17/b1/c.xml'},\n"
        "    {'level':'notice','msg':'stats','stats':{'transfers':2,'bytes':36,'errors':0}},\n"
        "]:\n"
        "    sys.stderr.write(json.dumps(rec)+'\\n')\n"
    )
    runner = SubprocessRunner()
    res = runner.execute(
        _make_python_invocation(code),
        timeout_sec=10,
        missing_is_idle=False,
        shutdown_event=threading.Event(),
    )
    assert res.status == "ok"
    assert res.files_transferred == 2
    assert len(res.transferred_files) == 2
    assert res.transferred_files[0] == {
        "path": "2026/12/17/b1/a.xml",
        "size": 12,
        "modified_time": "2026-12-17T09:00:00Z",
        "action": "Copied (new)",
    }
    assert res.transferred_files[1]["action"] == "Copied (replaced existing)"


def test_resolve_subfolder_filters_and_invocation_order() -> None:
    """Emits escaped depth-1 pruning rules before - /*/ and keeps --max-depth 2."""
    g = GlobalConfig.model_validate(make_global_dict(timezone="Asia/Kolkata"))
    s3 = S3Config.model_validate(make_s3_dict())
    ist = ZoneInfo("Asia/Kolkata")
    now_utc = datetime(2026, 12, 22, 12, 8, 5, tzinfo=ist).astimezone(timezone.utc)

    # Prefix + minute date format with max_age=2m, min_age=90s ->
    # start = floor(12:08:05 - 2m - 2m) = 12:04, end = floor(12:08:05 - 90s + 2m) = 12:08
    t_pruned = TargetConfig.model_validate(
        make_target_dict(
            daily_append=False,
            max_depth=2,
            max_age="2m",
            min_age="90s",
            exclude_patterns=["temp/"],
            subfolder_prefixes=["machineA0id1[@$@]"],
            subfolder_date_format="%Y-%m-%d-%H-%M",
            file_extensions=["xml", "csv"],
        )
    )
    rules = resolve_subfolder_filters(t_pruned, now_utc, "Asia/Kolkata", "2m")
    assert rules == [
        "+ /machineA0id1\\[@$@\\]2026-12-22-12-04*/",
        "+ /machineA0id1\\[@$@\\]2026-12-22-12-04*/*.{xml,csv}",
        "+ /machineA0id1\\[@$@\\]2026-12-22-12-05*/",
        "+ /machineA0id1\\[@$@\\]2026-12-22-12-05*/*.{xml,csv}",
        "+ /machineA0id1\\[@$@\\]2026-12-22-12-06*/",
        "+ /machineA0id1\\[@$@\\]2026-12-22-12-06*/*.{xml,csv}",
        "+ /machineA0id1\\[@$@\\]2026-12-22-12-07*/",
        "+ /machineA0id1\\[@$@\\]2026-12-22-12-07*/*.{xml,csv}",
        "+ /machineA0id1\\[@$@\\]2026-12-22-12-08*/",
        "+ /machineA0id1\\[@$@\\]2026-12-22-12-08*/*.{xml,csv}",
        "- /*/",
    ]

    inv = build_copy_invocation(
        global_cfg=g,
        target=t_pruned,
        s3_cfg=s3,
        resolved_subpath="2026/12/22",
        dry_run=False,
        base_env={},
        now_utc=now_utc,
    )
    assert inv.argv[inv.argv.index("--max-depth") + 1] == "2"
    assert "--no-traverse" in inv.argv
    assert "--update" in inv.argv and "--use-server-modtime" in inv.argv
    assert "--fast-list" not in inv.argv
    filters = [inv.argv[i + 1] for i, tok in enumerate(inv.argv) if tok == "--filter"]
    assert filters == [
        "- temp/",
        *rules,
        "- *",
    ]

    # Prefix-only (no subfolder_date_format) with single extension
    t_prefix_only = TargetConfig.model_validate(
        make_target_dict(
            daily_append=False,
            max_depth=2,
            subfolder_prefixes=["machineA0id1[@$@]"],
            subfolder_date_format=None,
            file_extensions=["xml"],
        )
    )
    assert resolve_subfolder_filters(t_prefix_only, now_utc, "Asia/Kolkata", "12h") == [
        "+ /machineA0id1\\[@$@\\]*/",
        "+ /machineA0id1\\[@$@\\]*/*.xml",
        "- /*/",
    ]

    # Empty subfolder_prefixes prepends unescaped * and collapses consecutive ** globs
    for fmt, expected_stem in [
        ("-%Y-%m-%d-%H-%M-", "*-2026-12-22-12-08-*"),
        ("-%H-%M-", "*-12-08-*"),
        ("%H-%M-", "*12-08-*"),
        ("%f_%Y-%m-%d", "*_2026-12-22*"),
    ]:
        t_no_prefix = TargetConfig.model_validate(
            make_target_dict(
                daily_append=False,
                max_depth=2,
                max_age="1m",
                min_age="0s",
                subfolder_prefixes=[],
                subfolder_date_format=fmt,
                file_extensions=["xml"],
            )
        )
        rules_np = resolve_subfolder_filters(t_no_prefix, now_utc, "Asia/Kolkata", "1m")
        assert rules_np is not None
        assert f"+ /{expected_stem}/" in rules_np
        assert f"+ /{expected_stem}/*.xml" in rules_np
        assert not any("**" in r for r in rules_np)
        assert rules_np[-1] == "- /*/"

    # Seconds, unpadded seconds, fractional seconds, and literal %%S handling (no **)
    for prefixes, fmt, expected_stem in [
        (["machineA0id1[@$@]"], "%Y-%m-%d-%H-%M-%S", "machineA0id1\\[@$@\\]2026-12-22-12-08-[0-9][0-9]*"),
        (["machineA0id1[@$@]"], "%Y-%m-%d-%H-%M-%S.%f", "machineA0id1\\[@$@\\]2026-12-22-12-08-[0-9][0-9].*"),
        ([], "-%H-%M-%S", "*-12-08-[0-9][0-9]*"),
        ([], "%H-%M-%S.%f_%Y-%m-%d", "*12-08-[0-9][0-9].*_2026-12-22*"),
        ([], "-%H-%M-%-S", "*-12-08-*"),
        ([], "-%H-%M-%_S", "*-12-08-*"),
        ([], "-%H-%M-%0S", "*-12-08-[0-9][0-9]*"),
        ([], "-%H-%M-%%S", "*-12-08-%S*"),
    ]:
        t_sec = TargetConfig.model_validate(
            make_target_dict(
                daily_append=False,
                max_depth=2,
                max_age="1m",
                min_age="0s",
                subfolder_prefixes=prefixes,
                subfolder_date_format=fmt,
                file_extensions=["xml"],
            )
        )
        rules_sec = resolve_subfolder_filters(t_sec, now_utc, "Asia/Kolkata", "1m")
        assert rules_sec is not None
        assert f"+ /{expected_stem}/" in rules_sec
        assert f"+ /{expected_stem}/*.xml" in rules_sec
        assert not any("**" in r for r in rules_sec)
        assert rules_sec[-1] == "- /*/"

    # Rollover subpath pruning: 00:10 IST with max_age=5m skips yesterday (2026/12/21)
    dt_rollover = datetime(2026, 12, 22, 0, 10, 0, tzinfo=ist).astimezone(timezone.utc)
    t_roll = TargetConfig.model_validate(
        make_target_dict(
            daily_append=False,
            max_depth=2,
            date_format="%Y/%m/%d",
            rollover_window_min=60,
            max_age="5m",
            min_age="10s",
            subfolder_prefixes=["mA"],
            subfolder_date_format="%Y-%m-%d-%H-%M",
            file_extensions=["xml"],
        )
    )
    assert (
        resolve_subfolder_filters(
            t_roll, dt_rollover, "Asia/Kolkata", "5m", resolved_subpath="2026/12/21"
        )
        == []
    )
    with pytest.raises(ValueError, match="no matching subfolder window"):
        build_copy_invocation(
            global_cfg=g,
            target=t_roll,
            s3_cfg=s3,
            resolved_subpath="2026/12/21",
            dry_run=False,
            base_env={},
            now_utc=dt_rollover,
        )
    today_rules = resolve_subfolder_filters(
        t_roll, dt_rollover, "Asia/Kolkata", "5m", resolved_subpath="2026/12/22"
    )
    assert today_rules is not None and len(today_rules) > 0

    # Argv guardrail: > 1000 rules drops stems when prefixes set, or disables (None) when unset
    t_big_pref = TargetConfig.model_validate(
        make_target_dict(
            max_depth=2,
            subfolder_prefixes=["mA", "mB", "mC", "mD", "mE"],
            subfolder_date_format="%Y-%m-%d-%H-%M",
            file_extensions=["xml"],
        )
    )
    assert resolve_subfolder_filters(t_big_pref, now_utc, "Asia/Kolkata", "72h") == [
        "+ /mA*/", "+ /mA*/*.xml",
        "+ /mB*/", "+ /mB*/*.xml",
        "+ /mC*/", "+ /mC*/*.xml",
        "+ /mD*/", "+ /mD*/*.xml",
        "+ /mE*/", "+ /mE*/*.xml",
        "- /*/",
    ]
    t_big_nopref = TargetConfig.model_validate(
        make_target_dict(
            max_depth=2,
            subfolder_prefixes=[],
            subfolder_date_format="%Y-%m-%d-%H-%M",
            file_extensions=["xml"],
        )
    )
    assert resolve_subfolder_filters(t_big_nopref, now_utc, "Asia/Kolkata", "72h") is None
    inv_fallback = build_copy_invocation(
        global_cfg=g,
        target=t_big_nopref,
        s3_cfg=s3,
        resolved_subpath=None,
        dry_run=False,
        base_env={},
        max_age_override="72h",
        now_utc=now_utc,
    )
    assert "--fast-list" in inv_fallback.argv
    assert "--no-traverse" not in inv_fallback.argv

    # DST spring-forward day stepping (America/New_York 2026-03-08 is a 23h day)
    ny = ZoneInfo("America/New_York")
    dt_dst = datetime(2026, 3, 9, 1, 0, 0, tzinfo=ny).astimezone(timezone.utc)
    t_day = TargetConfig.model_validate(
        make_target_dict(
            max_depth=2,
            max_age="48h",
            min_age="0s",
            subfolder_prefixes=["mA"],
            subfolder_date_format="%Y-%m-%d",
            file_extensions=["xml"],
        )
    )
    dst_rules = resolve_subfolder_filters(t_day, dt_dst, "America/New_York", "48h")
    assert dst_rules is not None
    assert "+ /mA2026-03-08*/" in dst_rules

    # Neither field set -> None (preserves legacy behavior)
    t_plain = TargetConfig.model_validate(make_target_dict(max_depth=2))
    assert resolve_subfolder_filters(t_plain, now_utc, "Asia/Kolkata", "12h") is None


def _build_smb2_neg_response(
    *,
    protocol_id: bytes = b"\xfeSMB",
    status: int = 0,
    command: int = 0,
    struct_size: int = 65,
    filetime: int | None = None,
) -> bytes:
    """Build a synthetic SMB2 NEGOTIATE response framed with NetBIOS length header."""
    import struct

    if filetime is None:
        filetime = int((time.time() + 11644473600) * 10_000_000)
    hdr = struct.pack(
        "<4sHHIHHIIQIIQ16s",
        protocol_id, 64, 0, status, command, 1, 0, 0, 0, 0, 0, 0, b"\x00" * 16,
    )
    body = bytearray(64)
    struct.pack_into("<H", body, 0, struct_size)
    struct.pack_into("<Q", body, 40, filetime)
    payload = hdr + bytes(body)
    return struct.pack(">I", len(payload)) + payload


def test_probe_smb_clock_skew_mock_server() -> None:
    """Verifies SMB2 NEGOTIATE skew calculation for ahead, in-sync, behind, and fail-open cases."""
    import socket

    def _run_with_response(resp_bytes: bytes | None, *, truncate: bool = False) -> float | None:
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(("127.0.0.1", 0))
        port = srv.getsockname()[1]
        srv.listen(1)

        def _serve() -> None:
            try:
                conn, _ = srv.accept()
                with conn:
                    req = conn.recv(4096)
                    assert req[4:8] == b"\xfeSMB"
                    if resp_bytes is None:
                        return
                    data = resp_bytes[:20] if truncate else resp_bytes
                    conn.sendall(data)
            finally:
                srv.close()

        t = threading.Thread(target=_serve, daemon=True)
        t.start()
        try:
            return probe_smb_clock_skew("127.0.0.1", port, timeout_sec=2.0)
        finally:
            t.join(timeout=2.0)

    # +180s ahead
    ft_ahead = int((time.time() + 180 + 11644473600) * 10_000_000)
    skew_ahead = _run_with_response(_build_smb2_neg_response(filetime=ft_ahead))
    assert skew_ahead is not None and abs(skew_ahead - 180.0) <= 2.0

    # In sync (0s)
    ft_sync = int((time.time() + 11644473600) * 10_000_000)
    skew_sync = _run_with_response(_build_smb2_neg_response(filetime=ft_sync))
    assert skew_sync is not None and abs(skew_sync) <= 2.0

    # -180s behind
    ft_behind = int((time.time() - 180 + 11644473600) * 10_000_000)
    skew_behind = _run_with_response(_build_smb2_neg_response(filetime=ft_behind))
    assert skew_behind is not None and abs(skew_behind + 180.0) <= 2.0

    # Fail-open cases
    assert _run_with_response(None) is None  # EOF immediately
    assert _run_with_response(_build_smb2_neg_response(), truncate=True) is None  # truncated
    assert _run_with_response(_build_smb2_neg_response(protocol_id=b"HTTP")) is None  # non-SMB2
    assert _run_with_response(_build_smb2_neg_response(status=0xC000000D)) is None  # non-zero NT status
    assert _run_with_response(_build_smb2_neg_response(filetime=0)) is None  # zero FILETIME

    # Unreachable / closed port
    tmp_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    tmp_sock.bind(("127.0.0.1", 0))
    closed_port = tmp_sock.getsockname()[1]
    tmp_sock.close()
    assert probe_smb_clock_skew("127.0.0.1", closed_port, timeout_sec=1.0) is None
