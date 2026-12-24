"""Thread-safe daily rotating CSV and JSONL audit logger with zip archiving and retention pruning."""

from __future__ import annotations

import csv
import json
import os
import re
import tempfile
import threading
import time
import zipfile
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from log_sync.runner import RcloneInvocation, RunResult

CSV_COLUMNS = [
    "timestamp_utc",
    "run_id",
    "target_name",
    "folder_resolved",
    "status",
    "duration_sec",
    "files_transferred",
    "bytes_transferred",
    "errors",
    "error_summary",
]

_DAILY_CSV_NAME_RE = re.compile(r"^audit-(\d{4})-(\d{2})-(\d{2})\.csv$")
_MONTHLY_CSV_NAME_RE = re.compile(r"^audit-(\d{4})-(\d{2})\.csv$")
_JSONL_NAME_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})\.jsonl$")
_ZIP_NAME_RE = re.compile(r"^audit-(\d{4})-(\d{2})-(\d{2})\.zip$")


def _parse_ymd(match: re.Match[str]) -> date | None:
    try:
        return date(int(match.group(1)), int(match.group(2)), int(match.group(3)))
    except ValueError:
        return None


class AuditLogger:
    """Thread-safe daily rotating CSV/JSONL logger with zip archiving and log retention."""

    def __init__(
        self,
        log_dir: Path,
        run_id: str,
        retention_days: int,
        secrets_to_redact: list[str],
        tz_name: str = "Asia/Kolkata",
        now_utc: datetime | None = None,
    ) -> None:
        self.log_dir = Path(log_dir)
        self.runs_dir = self.log_dir / "runs"
        self.run_id = run_id
        self.retention_days = retention_days
        self.tz = ZoneInfo(tz_name)
        self._lock = threading.Lock()
        self._secrets = sorted(
            {s for s in secrets_to_redact if s},
            key=len,
            reverse=True,
        )

        self.log_dir.mkdir(parents=True, exist_ok=True)
        self.runs_dir.mkdir(parents=True, exist_ok=True)

        ts_utc = self._normalize_utc(now_utc)
        self._last_rotated_date: date | None = None
        self._rotate_unlocked(ts_utc.astimezone(self.tz).date(), create_today=False)
        self._prune_unlocked(ts_utc)
        self._last_prune_mono = time.monotonic()

    @staticmethod
    def _normalize_utc(now_utc: datetime | None) -> datetime:
        return (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)

    def _local_date(self, ts_utc: datetime) -> date:
        return ts_utc.astimezone(self.tz).date()

    def redact(self, text: str) -> str:
        """Scrub all configured secrets from text."""
        if not text or not self._secrets:
            return text
        out = text
        for secret in self._secrets:
            out = out.replace(secret, "***REDACTED***")
        return out

    def _ensure_daily_files_unlocked(self, day: date) -> tuple[Path, Path]:
        date_str = day.strftime("%Y-%m-%d")
        csv_path = self.log_dir / f"audit-{date_str}.csv"
        jsonl_path = self.runs_dir / f"{date_str}.jsonl"

        self.log_dir.mkdir(parents=True, exist_ok=True)
        self.runs_dir.mkdir(parents=True, exist_ok=True)

        if not csv_path.exists() or csv_path.stat().st_size == 0:
            with csv_path.open("a", encoding="utf-8", newline="") as f_csv:
                writer = csv.writer(f_csv)
                writer.writerow(CSV_COLUMNS)
                f_csv.flush()

        if not jsonl_path.exists():
            with jsonl_path.open("a", encoding="utf-8") as f_jsonl:
                f_jsonl.flush()

        return csv_path, jsonl_path

    def _archive_day_files(self, zip_path: Path, files: list[Path]) -> None:
        """Atomically zip a day's audit CSV and JSONL files into log_dir and delete originals."""
        fd, tmp_name = tempfile.mkstemp(
            dir=self.log_dir,
            prefix=f".{zip_path.stem}.",
            suffix=".zip.tmp",
        )
        os.close(fd)
        tmp_path = Path(tmp_name)
        new_names = {p.name for p in files}
        try:
            with zipfile.ZipFile(tmp_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                if zip_path.exists():
                    with zipfile.ZipFile(zip_path, "r") as existing_zf:
                        for info in existing_zf.infolist():
                            if info.filename not in new_names:
                                zf.writestr(info, existing_zf.read(info.filename))
                for src in files:
                    zf.write(src, arcname=src.name)
            with tmp_path.open("rb") as fh:
                os.fsync(fh.fileno())
            os.replace(tmp_path, zip_path)
        except Exception:
            tmp_path.unlink(missing_ok=True)
            raise

        for src in files:
            src.unlink(missing_ok=True)

    def _rotate_unlocked(self, current_date: date, *, create_today: bool) -> list[Path]:
        """Zip any unarchived daily logs older than current_date and optionally create today's files."""
        pending_by_date: dict[date, list[Path]] = defaultdict(list)

        if self.log_dir.exists():
            for entry in sorted(self.log_dir.iterdir()):
                if not entry.is_file():
                    continue
                m = _DAILY_CSV_NAME_RE.match(entry.name)
                if not m:
                    continue
                file_date = _parse_ymd(m)
                if file_date is not None and file_date < current_date:
                    pending_by_date[file_date].append(entry)

        if self.runs_dir.exists():
            for entry in sorted(self.runs_dir.iterdir()):
                if not entry.is_file():
                    continue
                m = _JSONL_NAME_RE.match(entry.name)
                if not m:
                    continue
                file_date = _parse_ymd(m)
                if file_date is not None and file_date < current_date:
                    pending_by_date[file_date].append(entry)

        archived: list[Path] = []
        for file_date in sorted(pending_by_date):
            zip_path = self.log_dir / f"audit-{file_date.strftime('%Y-%m-%d')}.zip"
            self._archive_day_files(zip_path, pending_by_date[file_date])
            archived.append(zip_path)

        if create_today:
            self._ensure_daily_files_unlocked(current_date)

        return archived

    def rotate_if_needed(
        self,
        now_utc: datetime | None = None,
        *,
        create_today: bool = True,
    ) -> list[Path]:
        """Rotate previous days' logs to zip archives once per local day."""
        ts_utc = self._normalize_utc(now_utc)
        today = self._local_date(ts_utc)
        with self._lock:
            if self._last_rotated_date == today:
                return []
            archived = self._rotate_unlocked(today, create_today=create_today)
            self._last_rotated_date = today
            if archived or (time.monotonic() - self._last_prune_mono) >= 86400:
                self._prune_unlocked(ts_utc)
                self._last_prune_mono = time.monotonic()
            return archived

    def rotate_logs(
        self,
        now_utc: datetime | None = None,
        *,
        create_today: bool = True,
    ) -> list[Path]:
        """Unconditionally check and zip prior days' logs, optionally creating today's files."""
        ts_utc = self._normalize_utc(now_utc)
        today = self._local_date(ts_utc)
        with self._lock:
            archived = self._rotate_unlocked(today, create_today=create_today)
            self._last_rotated_date = today
            return archived

    def log_event(
        self,
        *,
        target_name: str,
        folder_resolved: str,
        result: RunResult,
        invocation: RcloneInvocation | None = None,
        now_utc: datetime | None = None,
    ) -> None:
        """Append one audit event to the daily CSV and daily JSONL files, rotating on new day."""
        ts_utc = self._normalize_utc(now_utc)
        event_date = self._local_date(ts_utc)
        date_str = event_date.strftime("%Y-%m-%d")
        timestamp_str = ts_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
        csv_path = self.log_dir / f"audit-{date_str}.csv"
        jsonl_path = self.runs_dir / f"{date_str}.jsonl"

        clean_summary = (
            self.redact(result.error_summary)
            .replace("\r", " ")
            .replace("\n", " ")[:300]
        )
        redacted_argv = (
            []
            if invocation is None
            else [self.redact(arg) for arg in invocation.redacted_argv]
        )
        stderr_tail = (
            []
            if result.status in ("ok", "idle")
            else [self.redact(line) for line in result.raw_stderr_tail]
        )

        csv_row = [
            timestamp_str,
            self.run_id,
            target_name,
            folder_resolved,
            result.status,
            f"{result.duration_sec:.3f}",
            result.files_transferred,
            result.bytes_transferred,
            result.errors,
            clean_summary,
        ]
        jsonl_record = {
            "timestamp_utc": timestamp_str,
            "run_id": self.run_id,
            "target_name": target_name,
            "folder_resolved": folder_resolved,
            "status": result.status,
            "duration_sec": result.duration_sec,
            "files_transferred": result.files_transferred,
            "bytes_transferred": result.bytes_transferred,
            "errors": result.errors,
            "error_summary": clean_summary,
            "daily_append": invocation.daily_append if invocation is not None else False,
            "max_age": invocation.max_age if invocation is not None else None,
            "min_age": invocation.min_age if invocation is not None else None,
            "exit_code": result.exit_code,
            "argv_redacted": redacted_argv,
            "stderr_tail": stderr_tail,
        }

        with self._lock:
            rotated: list[Path] = []
            if self._last_rotated_date is None or event_date > self._last_rotated_date:
                rotated = self._rotate_unlocked(event_date, create_today=False)
                self._last_rotated_date = event_date
            if rotated or (time.monotonic() - self._last_prune_mono) >= 86400:
                self._prune_unlocked(ts_utc)
                self._last_prune_mono = time.monotonic()

            need_header = not csv_path.exists() or csv_path.stat().st_size == 0
            with csv_path.open("a", encoding="utf-8", newline="") as f_csv:
                writer = csv.writer(f_csv)
                if need_header:
                    writer.writerow(CSV_COLUMNS)
                writer.writerow(csv_row)
                f_csv.flush()

            with jsonl_path.open("a", encoding="utf-8") as f_jsonl:
                f_jsonl.write(json.dumps(jsonl_record) + "\n")
                f_jsonl.flush()

    def prune_old_logs(self, now_utc: datetime | None = None) -> int:
        """Delete rotated zip archives, CSV, and JSONL files older than retention_days."""
        ts_utc = self._normalize_utc(now_utc)
        with self._lock:
            deleted = self._prune_unlocked(ts_utc)
            self._last_prune_mono = time.monotonic()
            return deleted

    def _prune_unlocked(self, now_utc: datetime) -> int:
        cutoff_dt = now_utc.astimezone(self.tz) - timedelta(days=self.retention_days)
        cutoff_ym = (cutoff_dt.year, cutoff_dt.month)
        cutoff_date = cutoff_dt.date()
        deleted = 0

        if self.log_dir.exists():
            for entry in self.log_dir.iterdir():
                if not entry.is_file():
                    continue
                if m := _ZIP_NAME_RE.match(entry.name) or _DAILY_CSV_NAME_RE.match(entry.name):
                    file_date = _parse_ymd(m)
                    if file_date is not None and file_date < cutoff_date:
                        entry.unlink()
                        deleted += 1
                    continue
                if m_monthly := _MONTHLY_CSV_NAME_RE.match(entry.name):
                    ym = (int(m_monthly.group(1)), int(m_monthly.group(2)))
                    if ym < cutoff_ym:
                        entry.unlink()
                        deleted += 1

        if self.runs_dir.exists():
            for entry in self.runs_dir.iterdir():
                if not entry.is_file():
                    continue
                m = _JSONL_NAME_RE.match(entry.name)
                if not m:
                    continue
                file_date = _parse_ymd(m)
                if file_date is not None and file_date < cutoff_date:
                    entry.unlink()
                    deleted += 1

        return deleted
