"""Thread-safe rotating CSV and JSONL audit logger with secret redaction and retention pruning."""

from __future__ import annotations

import csv
import json
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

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

_CSV_NAME_RE = re.compile(r"^audit-(\d{4})-(\d{2})\.csv$")
_JSONL_NAME_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})\.jsonl$")


class AuditLogger:
    """Thread-safe rotating CSV/JSONL logger with secret redaction and log retention."""

    def __init__(
        self,
        log_dir: Path,
        run_id: str,
        retention_days: int,
        secrets_to_redact: list[str],
    ) -> None:
        self.log_dir = Path(log_dir)
        self.runs_dir = self.log_dir / "runs"
        self.run_id = run_id
        self.retention_days = retention_days
        self._lock = threading.Lock()
        self._secrets = sorted(
            {s for s in secrets_to_redact if s},
            key=len,
            reverse=True,
        )

        self.log_dir.mkdir(parents=True, exist_ok=True)
        self.runs_dir.mkdir(parents=True, exist_ok=True)

        self.prune_old_logs()
        self._last_prune_mono = time.monotonic()

    def redact(self, text: str) -> str:
        """Scrub all configured secrets from text."""
        if not text or not self._secrets:
            return text
        out = text
        for secret in self._secrets:
            out = out.replace(secret, "***REDACTED***")
        return out

    def log_event(
        self,
        *,
        target_name: str,
        folder_resolved: str,
        result: RunResult,
        invocation: RcloneInvocation,
        now_utc: datetime | None = None,
    ) -> None:
        """Append one audit event to the monthly CSV and daily JSONL files."""
        ts = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
        timestamp_str = ts.strftime("%Y-%m-%dT%H:%M:%SZ")
        csv_path = self.log_dir / f"audit-{ts.strftime('%Y-%m')}.csv"
        jsonl_path = self.runs_dir / f"{ts.strftime('%Y-%m-%d')}.jsonl"

        clean_summary = (
            self.redact(result.error_summary)
            .replace("\r", " ")
            .replace("\n", " ")[:300]
        )
        redacted_argv = [self.redact(arg) for arg in invocation.redacted_argv]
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
            "daily_append": invocation.daily_append,
            "max_age": invocation.max_age,
            "min_age": invocation.min_age,
            "exit_code": result.exit_code,
            "argv_redacted": redacted_argv,
            "stderr_tail": stderr_tail,
        }

        with self._lock:
            if (time.monotonic() - self._last_prune_mono) >= 86400:
                self._prune_unlocked(ts)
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
        """Delete rotated CSV and JSONL files older than retention_days."""
        ts = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
        with self._lock:
            deleted = self._prune_unlocked(ts)
            self._last_prune_mono = time.monotonic()
            return deleted

    def _prune_unlocked(self, now_utc: datetime) -> int:
        cutoff_dt = now_utc - timedelta(days=self.retention_days)
        cutoff_ym = (cutoff_dt.year, cutoff_dt.month)
        cutoff_date = cutoff_dt.date()
        deleted = 0

        if self.log_dir.exists():
            for entry in self.log_dir.iterdir():
                if not entry.is_file():
                    continue
                m = _CSV_NAME_RE.match(entry.name)
                if not m:
                    continue
                ym = (int(m.group(1)), int(m.group(2)))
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
                try:
                    file_date = datetime(
                        int(m.group(1)), int(m.group(2)), int(m.group(3)), tzinfo=timezone.utc
                    ).date()
                except ValueError:
                    continue
                if file_date < cutoff_date:
                    entry.unlink()
                    deleted += 1

        return deleted
