"""Real rclone integration tests against local directories."""

from __future__ import annotations

import os
import shutil
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from log_sync.config import GlobalConfig, S3Config, TargetConfig
from log_sync.runner import (
    RcloneInvocation,
    SubprocessRunner,
    build_copy_invocation,
    resolve_folder_subpaths,
)
from tests.conftest import make_global_dict, make_s3_dict, make_target_dict

pytestmark = pytest.mark.skipif(
    shutil.which("rclone") is None,
    reason="rclone binary not installed",
)

_LOCAL_OVERRIDES = {
    "RCLONE_CONFIG_SRC_TYPE": "local",
    "RCLONE_CONFIG_DST_TYPE": "local",
}


def _age_file(path: Path, age_seconds: float) -> None:
    mtime = time.time() - age_seconds
    os.utime(path, (mtime, mtime))


def _run_local_copy(
    *,
    target: TargetConfig,
    src_dir: Path,
    dst_dir: Path,
    dry_run: bool = False,
    missing_is_idle: bool = False,
    now_utc: datetime | None = None,
):
    g = GlobalConfig.model_validate(make_global_dict())
    s3 = S3Config.model_validate(make_s3_dict())
    inv = build_copy_invocation(
        global_cfg=g,
        target=target,
        s3_cfg=s3,
        resolved_subpath=None,
        dry_run=dry_run,
        base_env=os.environ,
        now_utc=now_utc,
    )
    argv = list(inv.argv)
    argv[2] = f"src:{src_dir}"
    argv[3] = f"dst:{dst_dir}"
    env = dict(inv.env)
    env.update(_LOCAL_OVERRIDES)
    local_inv = RcloneInvocation(
        argv=argv,
        env=env,
        max_age=inv.max_age,
        min_age=inv.min_age,
        daily_append=inv.daily_append,
    )
    runner = SubprocessRunner()
    res = runner.execute(
        local_inv,
        timeout_sec=30,
        missing_is_idle=missing_is_idle,
        shutdown_event=threading.Event(),
    )
    return local_inv, res


def test_e2e_extension_allowlist_nondestructive_and_stats(tmp_path: Path) -> None:
    """Copies only allowed extensions, leaves source intact, and parses rclone stats."""
    src = tmp_path / "src"
    dst = tmp_path / "dst"
    src.mkdir()
    dst.mkdir()

    for name in ("a.xml", "b.csv", "c.tmp", "d.bak"):
        f = src / name
        f.write_text(f"payload-{name}", encoding="utf-8")
        _age_file(f, 300)

    target = TargetConfig.model_validate(
        make_target_dict(
            daily_append=False,
            max_depth=1,
            file_extensions=["xml", "csv"],
            min_age="10s",
        )
    )
    _, res = _run_local_copy(target=target, src_dir=src, dst_dir=dst)

    assert res.status == "ok"
    assert res.files_transferred == 2
    assert res.bytes_transferred > 0
    assert sorted(p.name for p in dst.iterdir()) == ["a.xml", "b.csv"]
    assert sorted(p.name for p in src.iterdir()) == ["a.xml", "b.csv", "c.tmp", "d.bak"]


def test_e2e_exclude_patterns_nested_and_fast_list(tmp_path: Path) -> None:
    """Excludes backup/ directory, traverses nested folders, and passes --fast-list."""
    src = tmp_path / "src"
    dst = tmp_path / "dst"
    (src / "item_01").mkdir(parents=True)
    (src / "backup").mkdir(parents=True)
    dst.mkdir()

    ok_file = src / "item_01" / "ok.xml"
    junk_file = src / "item_01" / "junk.tmp"
    skip_file = src / "backup" / "skip.xml"
    for f in (ok_file, junk_file, skip_file):
        f.write_text("data", encoding="utf-8")
        _age_file(f, 300)

    target = TargetConfig.model_validate(
        make_target_dict(
            daily_append=False,
            max_depth=2,
            file_extensions=["xml"],
            exclude_patterns=["backup/"],
            min_age="10s",
        )
    )
    inv, res = _run_local_copy(target=target, src_dir=src, dst_dir=dst)

    assert "--fast-list" in inv.argv
    assert res.status == "ok"
    copied = [p.relative_to(dst).as_posix() for p in dst.rglob("*") if p.is_file()]
    assert copied == ["item_01/ok.xml"]


def test_e2e_max_age_and_min_age_window(tmp_path: Path) -> None:
    """Enforces --max-age and --min-age window boundaries."""
    src = tmp_path / "src"
    dst = tmp_path / "dst"
    src.mkdir()
    dst.mkdir()

    too_old = src / "too_old.log"
    eligible = src / "eligible.log"
    too_new = src / "too_new.log"
    for f in (too_old, eligible, too_new):
        f.write_text("log", encoding="utf-8")

    _age_file(too_old, 90000)
    _age_file(eligible, 300)
    _age_file(too_new, 10)

    target = TargetConfig.model_validate(
        make_target_dict(
            daily_append=False,
            max_age="24h",
            min_age="60s",
            file_extensions=["log"],
        )
    )
    _, res = _run_local_copy(target=target, src_dir=src, dst_dir=dst)

    assert res.status == "ok"
    assert [p.name for p in dst.iterdir()] == ["eligible.log"]


def test_e2e_daily_append_reupload(tmp_path: Path) -> None:
    """daily_append=True copies immediately without min_age and re-uploads when appended."""
    src = tmp_path / "src"
    dst = tmp_path / "dst"
    src.mkdir()
    dst.mkdir()

    log_file = src / "too_new.log"
    log_file.write_text("line1\n", encoding="utf-8")

    target = TargetConfig.model_validate(
        make_target_dict(
            daily_append=True,
            min_age=None,
            max_depth=1,
            file_extensions=["log"],
        )
    )
    inv1, res1 = _run_local_copy(target=target, src_dir=src, dst_dir=dst)
    assert "--no-traverse" in inv1.argv
    assert "--s3-upload-cutoff" in inv1.argv
    assert "--ignore-size" in inv1.argv
    assert res1.status == "ok"
    assert (dst / "too_new.log").read_text(encoding="utf-8") == "line1\n"

    # Append bytes and advance mtime
    time.sleep(0.05)
    with log_file.open("a", encoding="utf-8") as f:
        f.write("line2-appended\n")
    new_t = time.time() + 2
    os.utime(log_file, (new_t, new_t))

    _, res2 = _run_local_copy(target=target, src_dir=src, dst_dir=dst)
    assert res2.status == "ok"
    assert (dst / "too_new.log").read_text(encoding="utf-8") == "line1\nline2-appended\n"


def test_e2e_max_depth_1_flat_only(tmp_path: Path) -> None:
    """max_depth=1 copies top-level files only and excludes subdirectories."""
    src = tmp_path / "src"
    dst = tmp_path / "dst"
    (src / "sub").mkdir(parents=True)
    dst.mkdir()

    top = src / "top.log"
    nested = src / "sub" / "nested.log"
    for f in (top, nested):
        f.write_text("data", encoding="utf-8")
        _age_file(f, 300)

    target = TargetConfig.model_validate(
        make_target_dict(
            daily_append=False,
            max_depth=1,
            file_extensions=["log"],
            min_age="10s",
        )
    )
    _, res = _run_local_copy(target=target, src_dir=src, dst_dir=dst)
    assert res.status == "ok"
    copied = [p.relative_to(dst).as_posix() for p in dst.rglob("*") if p.is_file()]
    assert copied == ["top.log"]


def test_e2e_midnight_rollover_and_missing_folder_idle(tmp_path: Path) -> None:
    """Rollover window copies yesterday+today folders; missing dated folder returns idle."""
    src = tmp_path / "src"
    dst = tmp_path / "dst"
    (src / "2026-12-15").mkdir(parents=True)
    (src / "2026-12-16").mkdir(parents=True)
    dst.mkdir()

    f1 = src / "2026-12-15" / "a.log"
    f2 = src / "2026-12-16" / "b.log"
    for f in (f1, f2):
        f.write_text("x", encoding="utf-8")
        _age_file(f, 120)

    target = TargetConfig.model_validate(
        make_target_dict(
            date_format="%Y-%m-%d",
            rollover_window_min=60,
            polling_interval_sec=300,
            min_age="10s",
            timeout_sec=180,
            file_extensions=["log"],
        )
    )
    ist = ZoneInfo("Asia/Kolkata")
    dt_0005 = datetime(2026, 12, 16, 0, 5, tzinfo=ist).astimezone(timezone.utc)
    subpaths = resolve_folder_subpaths(target, dt_0005, "Asia/Kolkata")
    assert subpaths == ["2026-12-15", "2026-12-16"]

    for sub in subpaths:
        assert sub is not None
        _, res = _run_local_copy(
            target=target,
            src_dir=src / sub,
            dst_dir=dst / sub,
            missing_is_idle=True,
        )
        assert res.status == "ok"

    assert (dst / "2026-12-15" / "a.log").is_file()
    assert (dst / "2026-12-16" / "b.log").is_file()

    # Missing today folder returns idle
    _, res_missing = _run_local_copy(
        target=target,
        src_dir=src / "2026-12-17",
        dst_dir=dst / "2026-12-17",
        missing_is_idle=True,
    )
    assert res_missing.status == "idle"


def test_e2e_filename_false_positive_regression(tmp_path: Path) -> None:
    """Copying a file named authentication_failed_logon_failure.log returns ok, not lockout."""
    src = tmp_path / "src"
    dst = tmp_path / "dst"
    src.mkdir()
    dst.mkdir()

    tricky = src / "authentication_failed_logon_failure.log"
    tricky.write_text("normal machine log", encoding="utf-8")
    _age_file(tricky, 120)

    target = TargetConfig.model_validate(
        make_target_dict(
            daily_append=False,
            max_depth=1,
            file_extensions=["log"],
            min_age="10s",
        )
    )
    _, res = _run_local_copy(target=target, src_dir=src, dst_dir=dst)
    assert res.status == "ok"
    assert res.lockout_match is None
    assert (dst / "authentication_failed_logon_failure.log").is_file()


def test_e2e_dry_run_creates_zero_files(tmp_path: Path) -> None:
    """dry_run=True runs cleanly and leaves destination empty."""
    src = tmp_path / "src"
    dst = tmp_path / "dst"
    src.mkdir()
    dst.mkdir()

    f = src / "sample.xml"
    f.write_text("<log/>", encoding="utf-8")
    _age_file(f, 120)

    target = TargetConfig.model_validate(
        make_target_dict(
            daily_append=False,
            max_depth=1,
            file_extensions=["xml"],
            min_age="10s",
        )
    )
    _, res = _run_local_copy(target=target, src_dir=src, dst_dir=dst, dry_run=True)
    assert res.status == "ok"
    assert list(dst.iterdir()) == []


def test_e2e_depth1_folder_pruning_with_max_depth_2(tmp_path: Path) -> None:
    """With max_depth=2 and depth-1 pruning rules, copies only matching board folders."""
    src = tmp_path / "src"
    dst = tmp_path / "dst"
    d_match = src / "machineA0id1[@$@]2026-12-22-12-08-05"
    d_old_time = src / "machineA0id1[@$@]2026-12-22-03-10-00"
    d_other_machine = src / "otherMachine0id9[@$@]2026-12-22-12-08-05"
    d_deep = d_match / "nested"
    for d in (d_match, d_old_time, d_other_machine, d_deep, dst):
        d.mkdir(parents=True)

    for f in (
        d_match / "file1.xml",
        d_match / "file2.XML",
        d_match / "notes.csv",
        d_match / "skip.tmp",
        d_deep / "too_deep.xml",
        d_old_time / "old.xml",
        d_other_machine / "wrong.xml",
        src / "stray_root.xml",
    ):
        f.write_text("payload", encoding="utf-8")
        _age_file(f, 120)

    ist = ZoneInfo("Asia/Kolkata")
    now_utc = datetime(2026, 12, 22, 12, 8, 5, tzinfo=ist).astimezone(timezone.utc)

    target = TargetConfig.model_validate(
        make_target_dict(
            daily_append=False,
            max_depth=2,
            max_age="5m",
            min_age="10s",
            subfolder_prefixes=["machineA0id1[@$@]"],
            subfolder_date_format="%Y-%m-%d-%H-%M",
            file_extensions=["xml", "csv"],
        )
    )
    inv, res = _run_local_copy(
        target=target,
        src_dir=src,
        dst_dir=dst,
        now_utc=now_utc,
    )
    assert res.status == "ok"
    assert inv.argv[inv.argv.index("--max-depth") + 1] == "2"
    assert "--no-traverse" in inv.argv
    assert "--fast-list" not in inv.argv
    assert "- /*/" in inv.argv
    copied = sorted(p.relative_to(dst).as_posix() for p in dst.rglob("*") if p.is_file())
    assert copied == [
        "machineA0id1[@$@]2026-12-22-12-08-05/file1.xml",
        "machineA0id1[@$@]2026-12-22-12-08-05/file2.XML",
        "machineA0id1[@$@]2026-12-22-12-08-05/notes.csv",
    ]


def test_e2e_subfolder_date_only_matches_leading_wildcard(tmp_path: Path) -> None:
    """When subfolder_prefixes is empty, + /*<stem>*/ matches date/time anywhere in folder name."""
    src = tmp_path / "src"
    dst = tmp_path / "dst"
    d_mid = src / "board1234-2026-12-22-12-08-05"
    d_start = src / "2026-12-22-12-08-05"
    d_old = src / "board1234-2026-12-22-03-10-00"
    for d in (d_mid, d_start, d_old, dst):
        d.mkdir(parents=True)

    for f in (d_mid / "a.xml", d_start / "b.xml", d_old / "c.xml"):
        f.write_text("payload", encoding="utf-8")
        _age_file(f, 120)

    ist = ZoneInfo("Asia/Kolkata")
    now_utc = datetime(2026, 12, 22, 12, 8, 5, tzinfo=ist).astimezone(timezone.utc)

    target = TargetConfig.model_validate(
        make_target_dict(
            daily_append=False,
            max_depth=2,
            max_age="5m",
            min_age="10s",
            subfolder_prefixes=[],
            subfolder_date_format="-%Y-%m-%d-%H-%M-",
            file_extensions=["xml"],
        )
    )
    inv, res = _run_local_copy(
        target=target,
        src_dir=src,
        dst_dir=dst,
        now_utc=now_utc,
    )
    assert res.status == "ok"
    assert "+ /*-2026-12-22-12-08-*/" in inv.argv
    copied = sorted(p.relative_to(dst).as_posix() for p in dst.rglob("*") if p.is_file())
    assert copied == ["board1234-2026-12-22-12-08-05/a.xml"]


def test_e2e_subfolder_seconds_wildcard_and_fractional(tmp_path: Path) -> None:
    """Wildcards %S -> [0-9][0-9] and %f -> * in rclone filters while preserving --max-age."""
    src = tmp_path / "src"
    dst = tmp_path / "dst"
    d_match = src / "12-08-42.123456_2026-12-22"
    d_single = src / "12-08-5.99_2026-12-22"
    d_old = src / "03-10-00.000001_2026-12-22"
    for d in (d_match, d_single, d_old, dst):
        d.mkdir(parents=True)

    for f in (d_match / "ok.xml", d_single / "bad_pad.xml", d_old / "old.xml"):
        f.write_text("payload", encoding="utf-8")
        _age_file(f, 120)

    ist = ZoneInfo("Asia/Kolkata")
    now_utc = datetime(2026, 12, 22, 12, 8, 5, tzinfo=ist).astimezone(timezone.utc)

    target = TargetConfig.model_validate(
        make_target_dict(
            daily_append=False,
            max_depth=2,
            max_age="5m",
            min_age="10s",
            subfolder_prefixes=[],
            subfolder_date_format="%H-%M-%S.%f_%Y-%m-%d",
            file_extensions=["xml"],
        )
    )
    inv, res = _run_local_copy(
        target=target,
        src_dir=src,
        dst_dir=dst,
        now_utc=now_utc,
    )
    assert res.status == "ok"
    assert "+ /*12-08-[0-9][0-9].*_2026-12-22*/" in inv.argv
    copied = sorted(p.relative_to(dst).as_posix() for p in dst.rglob("*") if p.is_file())
    assert copied == ["12-08-42.123456_2026-12-22/ok.xml"]
