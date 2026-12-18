"""Unit tests for log_sync.audit."""

from __future__ import annotations

import csv
import json
import threading
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from log_sync.audit import CSV_COLUMNS, AuditLogger
from log_sync.runner import RcloneInvocation, RunResult


def _make_inv(daily_append: bool = False) -> RcloneInvocation:
    return RcloneInvocation(
        argv=["rclone", "copy", "src:Logs", "dst:bucket/t1/Logs"],
        env={},
        max_age="24h",
        min_age="90s" if not daily_append else None,
        daily_append=daily_append,
    )


def _make_res(
    status: str = "ok",
    error_summary: str = "",
    raw_stderr_tail: list[str] | None = None,
) -> RunResult:
    return RunResult(
        status=status,  # type: ignore[arg-type]
        exit_code=0 if status in ("ok", "idle") else 1,
        duration_sec=0.42,
        files_transferred=2 if status == "ok" else 0,
        bytes_transferred=1024 if status == "ok" else 0,
        errors=0 if status in ("ok", "idle") else 1,
        error_summary=error_summary,
        lockout_match="0xc0000234" if status == "lockout" else None,
        raw_stderr_tail=raw_stderr_tail or [],
    )


def test_csv_header_once_and_jsonl_stderr_tail_filtering(tmp_path: Path) -> None:
    """Writes CSV header once and omits stderr_tail on ok/idle JSONL records."""
    logger = AuditLogger(
        log_dir=tmp_path,
        run_id="run123",
        retention_days=30,
        secrets_to_redact=[],
    )
    now = datetime(2026, 12, 16, 10, 0, tzinfo=timezone.utc)
    inv = _make_inv()

    logger.log_event(
        target_name="t1",
        folder_resolved="Logs",
        result=_make_res("ok", raw_stderr_tail=["info line"]),
        invocation=inv,
        now_utc=now,
    )
    logger.log_event(
        target_name="t1",
        folder_resolved="2026-12-16",
        result=_make_res("idle", raw_stderr_tail=["missing dir"]),
        invocation=inv,
        now_utc=now,
    )
    for err_status in ("error", "timeout", "lockout"):
        logger.log_event(
            target_name="t1",
            folder_resolved="Logs",
            result=_make_res(
                err_status,
                error_summary=f"failed with {err_status}",
                raw_stderr_tail=[f"stderr for {err_status}"],
            ),
            invocation=inv,
            now_utc=now,
        )

    csv_file = tmp_path / "audit-2026-12-16.csv"
    with csv_file.open("r", encoding="utf-8", newline="") as f:
        rows = list(csv.reader(f))
    assert rows[0] == CSV_COLUMNS
    assert len(rows) == 6  # 1 header + 5 events

    jsonl_file = tmp_path / "runs" / "2026-12-16.jsonl"
    records = [json.loads(line) for line in jsonl_file.read_text(encoding="utf-8").splitlines()]
    assert len(records) == 5
    assert records[0]["status"] == "ok" and records[0]["stderr_tail"] == []
    assert records[1]["status"] == "idle" and records[1]["stderr_tail"] == []
    assert records[2]["status"] == "error" and records[2]["stderr_tail"] == ["stderr for error"]
    assert records[3]["status"] == "timeout" and records[3]["stderr_tail"] == ["stderr for timeout"]
    assert records[4]["status"] == "lockout" and records[4]["stderr_tail"] == ["stderr for lockout"]


def test_secret_redaction_in_summary_and_stderr_tail(tmp_path: Path) -> None:
    """Redacts obscured SMB passwords and AWS keys in CSV and JSONL outputs."""
    smb_secret = "OBSCURED_SMB_PASS_XYZ"
    aws_secret = "AKIASECRETKEYVALUE"
    logger = AuditLogger(
        log_dir=tmp_path,
        run_id="runsec",
        retention_days=30,
        secrets_to_redact=[smb_secret, aws_secret],
    )
    now = datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc)
    logger.log_event(
        target_name="t1",
        folder_resolved="Logs",
        result=_make_res(
            "error",
            error_summary=f"auth failed pw={smb_secret}\nkey={aws_secret}",
            raw_stderr_tail=[f"line with {smb_secret} and {aws_secret}"],
        ),
        invocation=_make_inv(),
        now_utc=now,
    )

    csv_text = (tmp_path / "audit-2026-12-16.csv").read_text(encoding="utf-8")
    jsonl_text = (tmp_path / "runs" / "2026-12-16.jsonl").read_text(encoding="utf-8")
    for text in (csv_text, jsonl_text):
        assert smb_secret not in text
        assert aws_secret not in text
        assert "***REDACTED***" in text


def test_prune_old_logs(tmp_path: Path) -> None:
    """Deletes rotated zip, CSV, and JSONL files older than retention_days while keeping recent ones."""
    runs_dir = tmp_path / "runs"
    runs_dir.mkdir(parents=True)

    now = datetime(2026, 12, 16, 0, 0, tzinfo=timezone.utc)
    logger = AuditLogger(
        log_dir=tmp_path,
        run_id="prune",
        retention_days=30,
        secrets_to_redact=[],
        now_utc=now,
    )

    old_zip = tmp_path / "audit-2026-11-01.zip"
    keep_zip = tmp_path / "audit-2026-12-01.zip"
    old_legacy_csv = tmp_path / "audit-2026-09.csv"
    keep_legacy_csv = tmp_path / "audit-2026-11.csv"
    old_daily_csv = tmp_path / "audit-2026-11-10.csv"
    curr_csv = tmp_path / "audit-2026-12-16.csv"
    old_jsonl = runs_dir / "2026-11-01.jsonl"
    keep_jsonl = runs_dir / "2026-12-01.jsonl"

    for p in (
        old_zip,
        keep_zip,
        old_legacy_csv,
        keep_legacy_csv,
        old_daily_csv,
        curr_csv,
        old_jsonl,
        keep_jsonl,
    ):
        p.write_text("x\n", encoding="utf-8")

    deleted = logger.prune_old_logs(now_utc=now)
    assert deleted == 4
    assert not old_zip.exists()
    assert not old_legacy_csv.exists()
    assert not old_daily_csv.exists()
    assert not old_jsonl.exists()
    assert keep_zip.exists()
    assert keep_legacy_csv.exists()
    assert curr_csv.exists()
    assert keep_jsonl.exists()


def test_daily_rotation_zips_previous_day_and_creates_new_files(tmp_path: Path) -> None:
    """24h rollover zips yesterday's CSV and JSONL into log_dir and creates fresh daily files."""
    ist = ZoneInfo("Asia/Kolkata")
    day1_utc = datetime(2026, 12, 16, 23, 50, tzinfo=ist).astimezone(timezone.utc)
    day2_utc = datetime(2026, 12, 17, 0, 5, tzinfo=ist).astimezone(timezone.utc)

    logger = AuditLogger(
        log_dir=tmp_path,
        run_id="rot1",
        retention_days=30,
        secrets_to_redact=[],
        tz_name="Asia/Kolkata",
        now_utc=day1_utc,
    )
    inv = _make_inv()
    logger.log_event(
        target_name="t1",
        folder_resolved="Logs",
        result=_make_res("ok"),
        invocation=inv,
        now_utc=day1_utc,
    )

    day1_csv = tmp_path / "audit-2026-12-16.csv"
    day1_jsonl = tmp_path / "runs" / "2026-12-16.jsonl"
    assert day1_csv.is_file()
    assert day1_jsonl.is_file()
    expected_csv_bytes = day1_csv.read_bytes()
    expected_jsonl_bytes = day1_jsonl.read_bytes()

    # Cross midnight in Asia/Kolkata -> zips day 1 into log_dir and creates empty day 2 files
    archived = logger.rotate_if_needed(now_utc=day2_utc, create_today=True)
    zip_path = tmp_path / "audit-2026-12-16.zip"
    assert archived == [zip_path]
    assert zip_path.is_file()
    assert not day1_csv.exists()
    assert not day1_jsonl.exists()

    with zipfile.ZipFile(zip_path, "r") as zf:
        assert sorted(zf.namelist()) == ["2026-12-16.jsonl", "audit-2026-12-16.csv"]
        assert zf.read("audit-2026-12-16.csv") == expected_csv_bytes
        assert zf.read("2026-12-16.jsonl") == expected_jsonl_bytes

    day2_csv = tmp_path / "audit-2026-12-17.csv"
    day2_jsonl = tmp_path / "runs" / "2026-12-17.jsonl"
    assert day2_csv.is_file()
    assert day2_jsonl.is_file()
    assert day2_jsonl.read_text(encoding="utf-8") == ""

    # Logging on day 2 appends to the newly created files without duplicating the CSV header
    logger.log_event(
        target_name="t2",
        folder_resolved="Logs",
        result=_make_res("ok"),
        invocation=inv,
        now_utc=day2_utc,
    )
    with day2_csv.open("r", encoding="utf-8", newline="") as f:
        rows = list(csv.reader(f))
    assert rows[0] == CSV_COLUMNS
    assert len(rows) == 2
    assert rows[1][2] == "t2"
    assert len(day2_jsonl.read_text(encoding="utf-8").splitlines()) == 1


def test_rotation_on_timezone_boundary_and_startup_catchup(tmp_path: Path) -> None:
    """Uses configured timezone midnight boundary and archives unrotated past files at startup."""
    # 18:29 UTC is 23:59 IST on 2026-12-16; 18:30 UTC is 00:00 IST on 2026-12-17.
    before_midnight_utc = datetime(2026, 12, 16, 18, 29, tzinfo=timezone.utc)
    after_midnight_utc = datetime(2026, 12, 16, 18, 30, tzinfo=timezone.utc)

    logger = AuditLogger(
        log_dir=tmp_path,
        run_id="tz1",
        retention_days=30,
        secrets_to_redact=[],
        tz_name="Asia/Kolkata",
        now_utc=before_midnight_utc,
    )
    inv = _make_inv()
    logger.log_event(
        target_name="before",
        folder_resolved="Logs",
        result=_make_res("ok"),
        invocation=inv,
        now_utc=before_midnight_utc,
    )
    assert (tmp_path / "audit-2026-12-16.csv").is_file()
    assert (tmp_path / "runs" / "2026-12-16.jsonl").is_file()

    # Rollover triggered directly by log_event at 00:00 IST
    logger.log_event(
        target_name="after",
        folder_resolved="Logs",
        result=_make_res("ok"),
        invocation=inv,
        now_utc=after_midnight_utc,
    )
    assert (tmp_path / "audit-2026-12-16.zip").is_file()
    assert not (tmp_path / "audit-2026-12-16.csv").exists()
    assert not (tmp_path / "runs" / "2026-12-16.jsonl").exists()
    assert (tmp_path / "audit-2026-12-17.csv").is_file()
    assert (tmp_path / "runs" / "2026-12-17.jsonl").is_file()

    # New instance starting on day 3 archives leftover day 2 files (even if only one file exists)
    day3_utc = datetime(2026, 12, 17, 19, 0, tzinfo=timezone.utc)  # 2026-12-18 00:30 IST
    (tmp_path / "runs" / "2026-12-15.jsonl").write_text('{"orphan": true}\n', encoding="utf-8")
    AuditLogger(
        log_dir=tmp_path,
        run_id="tz2",
        retention_days=30,
        secrets_to_redact=[],
        tz_name="Asia/Kolkata",
        now_utc=day3_utc,
    )
    assert (tmp_path / "audit-2026-12-17.zip").is_file()
    assert (tmp_path / "audit-2026-12-15.zip").is_file()
    assert not (tmp_path / "audit-2026-12-17.csv").exists()
    assert not (tmp_path / "runs" / "2026-12-17.jsonl").exists()
    assert not (tmp_path / "runs" / "2026-12-15.jsonl").exists()


def test_concurrent_writes_from_8_threads(tmp_path: Path) -> None:
    """8 threads writing concurrently produce intact CSV rows and valid JSONL lines."""
    logger = AuditLogger(
        log_dir=tmp_path,
        run_id="conc",
        retention_days=30,
        secrets_to_redact=[],
    )
    now = datetime(2026, 12, 16, 15, 0, tzinfo=timezone.utc)
    inv = _make_inv()

    def _worker(tid: int) -> None:
        for i in range(10):
            logger.log_event(
                target_name=f"t_{tid}_{i}",
                folder_resolved="Logs",
                result=_make_res("ok"),
                invocation=inv,
                now_utc=now,
            )

    threads = [threading.Thread(target=_worker, args=(idx,)) for idx in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5.0)

    csv_file = tmp_path / "audit-2026-12-16.csv"
    with csv_file.open("r", encoding="utf-8", newline="") as f:
        rows = list(csv.reader(f))
    assert len(rows) == 81  # 1 header + 80 rows

    jsonl_file = tmp_path / "runs" / "2026-12-16.jsonl"
    lines = jsonl_file.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 80
    for line in lines:
        parsed = json.loads(line)
        assert parsed["status"] == "ok"
