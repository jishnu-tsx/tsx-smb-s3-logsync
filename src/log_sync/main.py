"""CLI entrypoint, single-instance lock, and per-IP/auth-serialized polling scheduler."""

from __future__ import annotations

import argparse
import errno
import fcntl
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import uuid
from collections.abc import Mapping
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import datetime, timezone
from functools import partial
from pathlib import Path
from typing import IO, Any

import dotenv
import yaml
from pydantic import ValidationError

from log_sync.audit import AuditLogger
from log_sync.config import (
    EXIT_CIRCUIT_BREAKER,
    EXIT_CONFIG_ERROR,
    EXIT_DEPENDENCY_ERROR,
    EXIT_LOCK_HELD,
    EXIT_OK,
    AppConfig,
    TargetConfig,
    load_config,
    validate_duration,
)
from log_sync.runner import (
    CircuitBreaker,
    RunResult,
    SubprocessRunner,
    build_copy_invocation,
    probe_smb_clock_skew,
    resolve_folder_subpaths,
    resolve_subfolder_filters,
)


class LockAlreadyHeldError(RuntimeError):
    """Raised when another daemon instance already holds the lock file."""


class SingleInstanceLock:
    """Truncating non-blocking POSIX flock wrapper."""

    def __init__(self, lock_file: Path) -> None:
        self.lock_file = Path(lock_file)
        self._fp: IO[str] | None = None

    def acquire(self) -> None:
        """Acquire exclusive non-blocking flock and record current PID."""
        self.lock_file.parent.mkdir(parents=True, exist_ok=True)
        fp = self.lock_file.open("a+", encoding="utf-8")
        try:
            fcntl.flock(fp.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            fp.close()
            if exc.errno in (errno.EAGAIN, errno.EACCES, errno.EWOULDBLOCK):
                raise LockAlreadyHeldError(
                    f"Lock file already held: {self.lock_file}"
                ) from exc
            raise
        fp.seek(0)
        fp.truncate()
        fp.write(f"{os.getpid()}\n")
        fp.flush()
        self._fp = fp

    def release(self) -> None:
        """Unlock and close the lock file."""
        if self._fp is not None:
            try:
                fcntl.flock(self._fp.fileno(), fcntl.LOCK_UN)
            finally:
                self._fp.close()
                self._fp = None


class SyncScheduler:
    """Per-IP and startup-auth-serialized 24x7 polling scheduler."""

    def __init__(
        self,
        config: AppConfig,
        runner: SubprocessRunner,
        audit: AuditLogger,
        circuit_breaker: CircuitBreaker,
        *,
        dry_run: bool = False,
        run_once: bool = False,
        max_age_override: str | None = None,
        base_env: Mapping[str, str] | None = None,
    ) -> None:
        self.config = config
        self.runner = runner
        self.audit = audit
        self.circuit_breaker = circuit_breaker
        self.dry_run = dry_run
        self.run_once = run_once
        self.max_age_override = max_age_override
        self.base_env = dict(os.environ) if base_env is None else dict(base_env)
        self._manifest_path = Path(self.config.global_.log_dir) / "pending" / "manifest.txt"
        self._inflight_dir = Path(self.config.global_.log_dir) / "inflight"
        self._manifest_lock = threading.Lock()

        self.shutdown_event = threading.Event()
        self._state_lock = threading.Lock()
        self._enabled_targets = [t for t in config.targets if t.enabled]
        startup_ts = time.time()
        self._schedule: dict[tuple[str, str, str, str], dict[str, Any]] = {
            t.target_key: {"next_run_at": startup_ts, "is_running": False}
            for t in self._enabled_targets
        }
        self._active_ip_counts: dict[str, int] = {}
        self._verified_creds: set[tuple[str | None, str, str | None]] = set()
        self._in_flight_unverified_creds: set[tuple[str | None, str, str | None]] = set()
        self._idle_since: dict[tuple[str, str, str, str], float | None] = {}
        self._last_idle_alert: dict[tuple[str, str, str, str], float] = {}
        self._clock_skew_ips: dict[str, tuple[float, float]] = {}
        self._clock_behind_alerts: dict[tuple[str, str, str, str], float] = {}
        self._completed_once: set[tuple[str, str, str, str]] = set()
        self._heartbeat_path = Path(self.config.global_.log_dir) / "heartbeat.log"
        self._heartbeat_interval_sec = 10.0
        self._last_heartbeat_mono = 0.0
        self._target_deadlines: dict[tuple[str, str, str, str], float] = {}
        self._audit_write_ok = True
        self._audit_rotate_ok = True
        self._all_quarantined = False

    def _signal_handler(self, signum: int, frame: Any) -> None:
        # Signal handler MUST ONLY set shutdown_event (no locks, I/O, or sleeps).
        self.shutdown_event.set()

    def install_signal_handlers(self) -> None:
        """Install SIGINT and SIGTERM handlers."""
        signal.signal(signal.SIGINT, self._signal_handler)
        signal.signal(signal.SIGTERM, self._signal_handler)

    def _on_future_done(self, target_label: str, fut: Future[None]) -> None:
        if fut.cancelled():
            return
        exc = fut.exception()
        if exc is not None:
            print(
                f"ERROR: Uncaught worker exception for target '{target_label}': {exc}",
                file=sys.stderr,
            )
            traceback.print_exception(
                type(exc), exc, exc.__traceback__, file=sys.stderr
            )

    def _all_once_finished_unlocked(self) -> bool:
        if any(st["is_running"] for st in self._schedule.values()):
            return False
        for t in self._enabled_targets:
            if (
                t.target_key not in self._completed_once
                and not self.circuit_breaker.is_quarantined(t)
            ):
                return False
        return True

    @staticmethod
    def _fsync_dir(path: Path) -> None:
        """Flush directory metadata so newly created/renamed entries survive power loss."""
        try:
            dir_fd = os.open(path, os.O_RDONLY)
        except OSError:
            return
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)

    def _write_inflight_marker(
        self,
        target: TargetConfig,
        subpath: str | None,
    ) -> Path:
        """Atomically write and fsync a private WAL marker before rclone starts."""
        _, s3_prefix = target.build_s3_dest_path(self.config.s3, subpath).split("/", 1)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        marker_path = (
            self._inflight_dir / f"{stamp}_{target.side}_{target.name}_{uuid.uuid4().hex[:8]}.txt"
        )
        self._inflight_dir.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            dir=self._inflight_dir,
            prefix=f".{marker_path.stem}.",
            suffix=".tmp",
        )
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(f"{s3_prefix}\n")
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_path, marker_path)
            self._fsync_dir(self._inflight_dir)
        except Exception:
            tmp_path.unlink(missing_ok=True)
            raise
        return marker_path

    def _append_manifest_lines(self, lines: list[str]) -> bool:
        """Append lines to pending/manifest.txt with flush + fsync under _manifest_lock."""
        if not lines:
            return True
        payload = "\n".join(lines) + "\n"
        try:
            with self._manifest_lock:
                created_dir = not self._manifest_path.parent.exists()
                self._manifest_path.parent.mkdir(parents=True, exist_ok=True)
                with self._manifest_path.open("a", encoding="utf-8") as fh:
                    fh.write(payload)
                    fh.flush()
                    os.fsync(fh.fileno())
                if created_dir:
                    self._fsync_dir(self._manifest_path.parent)
            return True
        except OSError as exc:
            print(
                f"ERROR: Failed to write copy manifest '{self._manifest_path}': {exc}",
                file=sys.stderr,
            )
            return False

    def _append_copied_manifest(
        self,
        target: TargetConfig,
        subpath: str | None,
        transferred_files: list[dict[str, Any]],
    ) -> bool:
        """Append each copied file's S3 key to pending/manifest.txt after rclone finishes."""
        _, s3_prefix = target.build_s3_dest_path(self.config.s3, subpath).split("/", 1)
        keys: list[str] = []
        for entry in transferred_files:
            rel_path = str(entry.get("path", "")).lstrip("/")
            if rel_path:
                keys.append(f"{s3_prefix}/{rel_path}")
        return self._append_manifest_lines(keys)

    def _recover_inflight_markers(self) -> int:
        """Promote any leftover logs/inflight/ markers from a crashed run into manifest.txt."""
        if not self._inflight_dir.is_dir():
            return 0
        recovered = 0
        for entry in sorted(self._inflight_dir.iterdir()):
            if not entry.is_file():
                continue
            if entry.name.startswith(".") and entry.suffix == ".tmp":
                entry.unlink(missing_ok=True)
                continue
            if entry.suffix != ".txt" or entry.name.startswith("."):
                continue
            try:
                prefix = entry.read_text(encoding="utf-8").strip()
            except OSError as exc:
                print(
                    f"ERROR: Cannot read inflight marker '{entry}': {exc}",
                    file=sys.stderr,
                )
                continue
            if not prefix or self._append_manifest_lines([f"RESCAN {prefix}"]):
                entry.unlink(missing_ok=True)
                if prefix:
                    recovered += 1
        if recovered > 0:
            self._fsync_dir(self._inflight_dir)
            print(
                f"WARNING: Recovered {recovered} crashed inflight cycle(s) as RESCAN entries in {self._manifest_path}",
                file=sys.stderr,
            )
        return recovered

    def _rotate_audit_logs(self) -> None:
        rotate_fn = getattr(self.audit, "rotate_if_needed", None)
        if not callable(rotate_fn):
            return
        try:
            rotate_fn(create_today=True)
            with self._state_lock:
                self._audit_rotate_ok = True
        except Exception as exc:
            with self._state_lock:
                self._audit_rotate_ok = False
            print(
                f"ERROR: Failed to rotate audit logs: {exc}",
                file=sys.stderr,
            )

    def _write_heartbeat(self, *, force: bool = False) -> None:
        now_mono = time.monotonic()
        if not force and (now_mono - self._last_heartbeat_mono) < (
            self._heartbeat_interval_sec - 0.5
        ):
            return
        with self._state_lock:
            overdue_at = (
                int(min(self._target_deadlines.values()))
                if self._target_deadlines
                else 0
            )
            active_workers = len(self._target_deadlines)
            audit_ok = 1 if (self._audit_write_ok and self._audit_rotate_ok) else 0

        payload = (
            f"ts={int(time.time())}\n"
            f"overdue_at={overdue_at}\n"
            f"audit_ok={audit_ok}\n"
            f"active_workers={active_workers}\n"
        )
        tmp_path = self._heartbeat_path.with_name(f".{self._heartbeat_path.name}.tmp")
        try:
            self._heartbeat_path.parent.mkdir(parents=True, exist_ok=True)
            tmp_path.write_text(payload, encoding="utf-8")
            os.replace(tmp_path, self._heartbeat_path)
            self._last_heartbeat_mono = now_mono
        except OSError as exc:
            tmp_path.unlink(missing_ok=True)
            print(
                f"ERROR: Failed to write heartbeat '{self._heartbeat_path}': {exc}",
                file=sys.stderr,
            )

    def run(self) -> int:
        """Run the polling scheduler until shutdown, circuit breaker trip, or --once completion."""
        target_names = ", ".join(
            f"{t.plant_name}/{t.bay_name}/{t.side}/{t.name}"
            for t in self._enabled_targets
        )
        print(
            f"INFO: log_sync started targets=[{target_names}] "
            f"dry_run={self.dry_run} once={self.run_once} "
            f"s3_prefix={self.config.s3.bucket}/{self.config.s3.prefix}",
            flush=True,
        )
        self._rotate_audit_logs()
        self._write_heartbeat(force=True)
        if not self.dry_run:
            self._recover_inflight_markers()

        executor = ThreadPoolExecutor(
            max_workers=self.config.global_.max_concurrent_targets
        )
        try:
            while not self.shutdown_event.is_set() and not self.circuit_breaker.is_tripped():
                to_submit: list[TargetConfig] = []
                with self._state_lock:
                    if self.run_once and self._all_once_finished_unlocked():
                        break

                    now = time.time()
                    active_count = sum(
                        1 for st in self._schedule.values() if st["is_running"]
                    )
                    if active_count == 0 and all(
                        self.circuit_breaker.is_quarantined(t)
                        for t in self._enabled_targets
                    ):
                        print(
                            "CRITICAL: All enabled targets are quarantined due to auth failures. "
                            f"Exiting with code {EXIT_CIRCUIT_BREAKER}.",
                            file=sys.stderr,
                        )
                        self._all_quarantined = True
                        break
                    for target in self._enabled_targets:
                        if active_count >= self.config.global_.max_concurrent_targets:
                            break
                        if self.run_once and target.target_key in self._completed_once:
                            continue
                        st = self._schedule[target.target_key]
                        if st["is_running"] or now < st["next_run_at"]:
                            continue
                        if self.circuit_breaker.is_quarantined(target):
                            continue
                        if (
                            self._active_ip_counts.get(target.ip, 0)
                            >= self.config.global_.max_concurrent_per_ip
                        ):
                            continue
                        cred = target.credential_key
                        if (
                            cred not in self._verified_creds
                            and cred in self._in_flight_unverified_creds
                        ):
                            continue

                        st["is_running"] = True
                        subpath_mult = (
                            2
                            if (target.date_format and target.rollover_window_min > 0)
                            else 1
                        )
                        self._target_deadlines[target.target_key] = now + subpath_mult * (
                            target.timeout_sec + 30
                        )
                        self._active_ip_counts[target.ip] = (
                            self._active_ip_counts.get(target.ip, 0) + 1
                        )
                        if cred not in self._verified_creds:
                            self._in_flight_unverified_creds.add(cred)
                        active_count += 1
                        to_submit.append(target)

                for target in to_submit:
                    fut = executor.submit(self._execute_target, target)
                    fut.add_done_callback(
                        partial(self._on_future_done, f"{target.side}/{target.name}")
                    )

                with self._state_lock:
                    if self.run_once and self._all_once_finished_unlocked():
                        break

                self._rotate_audit_logs()
                self._write_heartbeat()
                self.shutdown_event.wait(timeout=self.config.global_.tick_interval_sec)
        finally:
            if self.circuit_breaker.is_tripped() or self.shutdown_event.is_set():
                self.runner.terminate_all_active()
            executor.shutdown(wait=True, cancel_futures=True)

        if self.circuit_breaker.is_tripped() or self._all_quarantined:
            return EXIT_CIRCUIT_BREAKER
        return EXIT_OK

    def _execute_target(self, target: TargetConfig) -> None:
        try:
            if (
                self.circuit_breaker.is_tripped()
                or self.circuit_breaker.is_quarantined(target)
                or self.shutdown_event.is_set()
            ):
                return

            max_ahead = self.config.global_.max_clock_ahead_sec
            if max_ahead > 0:
                skew_sec = probe_smb_clock_skew(
                    target.ip,
                    target.port,
                    timeout_sec=min(5.0, float(target.contimeout_sec)),
                )
                now_ts = time.time()
                if skew_sec is not None and skew_sec > max_ahead:
                    err_summary = (
                        f"Remote SMB clock on {target.ip}:{target.port} is "
                        f"{skew_sec:+.2f}s ahead of collector UTC "
                        f"(threshold {max_ahead}s); pausing target '{target.name}' "
                        f"until clock is corrected."
                    )
                    should_alert = False
                    with self._state_lock:
                        prev = self._clock_skew_ips.get(target.ip)
                        if prev is None or (now_ts - prev[1]) >= 3600:
                            self._clock_skew_ips[target.ip] = (skew_sec, now_ts)
                            should_alert = True
                        else:
                            self._clock_skew_ips[target.ip] = (skew_sec, prev[1])
                    if should_alert:
                        print(f"ERROR: {err_summary}", file=sys.stderr)

                    skew_result = RunResult(
                        status="clock_skew",
                        exit_code=None,
                        duration_sec=0.0,
                        files_transferred=0,
                        bytes_transferred=0,
                        errors=1,
                        error_summary=err_summary,
                        lockout_match=None,
                        raw_stderr_tail=[],
                    )
                    try:
                        self.audit.log_event(
                            target_name=target.name,
                            folder_resolved=target.smb_full_path,
                            result=skew_result,
                            invocation=None,
                        )
                        with self._state_lock:
                            self._audit_write_ok = True
                    except Exception as exc:
                        with self._state_lock:
                            self._audit_write_ok = False
                        print(
                            f"ERROR: Failed to write audit log for '{target.name}': {exc}",
                            file=sys.stderr,
                        )
                    with self._state_lock:
                        self._completed_once.add(target.target_key)
                    return

                if skew_sec is not None:
                    with self._state_lock:
                        prev_skew = self._clock_skew_ips.pop(target.ip, None)
                    if prev_skew is not None:
                        print(
                            f"INFO: Remote SMB clock on {target.ip}:{target.port} recovered "
                            f"({skew_sec:+.2f}s vs collector UTC, threshold {max_ahead}s); "
                            f"resuming target '{target.name}'.",
                            flush=True,
                        )
                    if skew_sec < -max_ahead and target.subfolder_date_format:
                        should_warn = False
                        with self._state_lock:
                            last_warn = self._clock_behind_alerts.get(target.target_key, 0.0)
                            if (now_ts - last_warn) >= 3600:
                                self._clock_behind_alerts[target.target_key] = now_ts
                                should_warn = True
                        if should_warn:
                            print(
                                f"WARNING: Remote SMB clock on {target.ip}:{target.port} is "
                                f"{skew_sec:+.2f}s behind collector UTC (target '{target.name}'); "
                                f"subfolder_date_format time pruning may miss folders.",
                                file=sys.stderr,
                            )

            now_utc = datetime.now(timezone.utc)
            subpaths = resolve_folder_subpaths(
                target,
                now_utc,
                self.config.global_.timezone,
            )
            missing_is_idle = target.date_format is not None
            had_lockout = False
            all_idle = True
            ran_any = False
            eff_max_age = target.effective_max_age(
                self.config.global_, override=self.max_age_override
            )

            for subpath in subpaths:
                if self.circuit_breaker.is_tripped() or self.shutdown_event.is_set():
                    break

                subfolder_filters = resolve_subfolder_filters(
                    target=target,
                    now_utc=now_utc,
                    tz_name=self.config.global_.timezone,
                    eff_max_age=eff_max_age,
                    resolved_subpath=subpath,
                )
                if subfolder_filters is not None and len(subfolder_filters) == 0:
                    continue

                inflight_path: Path | None = None
                if not self.dry_run:
                    inflight_path = self._write_inflight_marker(target, subpath)

                invocation = build_copy_invocation(
                    global_cfg=self.config.global_,
                    target=target,
                    s3_cfg=self.config.s3,
                    resolved_subpath=subpath,
                    dry_run=self.dry_run,
                    base_env=self.base_env,
                    max_age_override=self.max_age_override,
                    now_utc=now_utc,
                )
                ran_any = True
                res = self.runner.execute(
                    invocation,
                    timeout_sec=target.timeout_sec,
                    missing_is_idle=missing_is_idle,
                    shutdown_event=self.shutdown_event,
                )

                if not self.dry_run:
                    manifest_ok = True
                    if res.transferred_files:
                        manifest_ok = self._append_copied_manifest(
                            target, subpath, res.transferred_files
                        )
                    if manifest_ok and inflight_path is not None:
                        inflight_path.unlink(missing_ok=True)

                folder_resolved = subpath if subpath is not None else target.smb_full_path
                try:
                    self.audit.log_event(
                        target_name=target.name,
                        folder_resolved=folder_resolved,
                        result=res,
                        invocation=invocation,
                    )
                    with self._state_lock:
                        self._audit_write_ok = True
                except Exception as exc:
                    with self._state_lock:
                        self._audit_write_ok = False
                    print(
                        f"ERROR: Failed to write audit log for '{target.name}': {exc}",
                        file=sys.stderr,
                    )

                err_note = (
                    f" error={self.audit.redact(res.error_summary)}"
                    if res.error_summary
                    else ""
                )
                print(
                    f"INFO: target={target.name} folder={folder_resolved} "
                    f"status={res.status} files={res.files_transferred} "
                    f"bytes={res.bytes_transferred} duration={res.duration_sec:.2f}s{err_note}",
                    flush=True,
                )

                if res.status != "idle":
                    all_idle = False

                if res.status == "lockout":
                    had_lockout = True
                    reason = res.lockout_match or "auth lockout"
                    is_global = self.circuit_breaker.trip(target, reason)
                    if is_global:
                        print(
                            f"CRITICAL: AD lockout/auth failure on target '{target.name}' "
                            f"({reason}). Tripping global circuit breaker (exit {EXIT_CIRCUIT_BREAKER}).",
                            file=sys.stderr,
                        )
                        self.runner.terminate_all_active()
                    else:
                        print(
                            f"ERROR: Local account auth failure on target '{target.name}' "
                            f"({reason}). Target quarantined for remainder of daemon run.",
                            file=sys.stderr,
                        )
                    break

            with self._state_lock:
                tkey = target.target_key
                if ran_any:
                    if not had_lockout and not self.shutdown_event.is_set():
                        self._verified_creds.add(target.credential_key)

                    now_ts = time.time()
                    if missing_is_idle and all_idle and not had_lockout:
                        if self._idle_since.get(tkey) is None:
                            self._idle_since[tkey] = now_ts
                        idle_start = self._idle_since[tkey]
                        assert idle_start is not None
                        idle_threshold = self.config.global_.idle_alert_hours * 3600
                        if (now_ts - idle_start) >= idle_threshold:
                            last_alert = self._last_idle_alert.get(tkey, 0.0)
                            if (now_ts - last_alert) >= 6 * 3600:
                                self._last_idle_alert[tkey] = now_ts
                                print(
                                    f"WARNING: target '{target.plant_name}/{target.bay_name}/{target.side}/{target.name}' has been continuously idle "
                                    f"for > {self.config.global_.idle_alert_hours}h — verify smb_subpath/share",
                                    file=sys.stderr,
                                )
                    elif not all_idle:
                        self._idle_since[tkey] = None

                # Keep outside `if ran_any:` so --once finishes cleanly even if all subpaths skipped.
                self._completed_once.add(tkey)
        finally:
            with self._state_lock:
                self._target_deadlines.pop(target.target_key, None)
                self._schedule[target.target_key]["is_running"] = False
                self._schedule[target.target_key]["next_run_at"] = (
                    time.time() + target.polling_interval_sec
                )
                remaining = self._active_ip_counts.get(target.ip, 0) - 1
                if remaining > 0:
                    self._active_ip_counts[target.ip] = remaining
                else:
                    self._active_ip_counts.pop(target.ip, None)
                self._in_flight_unverified_creds.discard(target.credential_key)


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="log_sync",
        description="SMB-to-S3 Log Sync Daemon",
    )
    parser.add_argument("--config", required=True, help="Path to targets.yaml")
    parser.add_argument(
        "--env-file",
        default=None,
        help="Optional path to .env file (default: .env if present)",
    )
    parser.add_argument(
        "--validate-only",
        action="store_true",
        help="Validate configuration and rclone dependency, then exit",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Pass --dry-run to rclone copy",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Execute one polling cycle for all enabled targets, then exit",
    )
    parser.add_argument(
        "--max-age-override",
        default=None,
        help="Override effective max_age for manual backfill (e.g. 72h)",
    )
    return parser


def _has_aws_env_credentials(env: Mapping[str, str]) -> bool:
    return bool(
        env.get("AWS_ACCESS_KEY_ID", "").strip()
        and env.get("AWS_SECRET_ACCESS_KEY", "").strip()
    )


def _has_aws_cli_credentials(env: Mapping[str, str]) -> bool:
    shared_creds = env.get("AWS_SHARED_CREDENTIALS_FILE", "").strip()
    if shared_creds and Path(shared_creds).is_file():
        return True
    shared_cfg = env.get("AWS_CONFIG_FILE", "").strip()
    if shared_cfg and Path(shared_cfg).is_file():
        return True
    home_str = env.get("HOME", "").strip()
    home_dir = Path(home_str) if home_str else Path.home()
    return (
        (home_dir / ".aws" / "credentials").is_file()
        or (home_dir / ".aws" / "config").is_file()
    )


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint."""
    parser = _build_arg_parser()
    args = parser.parse_args(argv)

    # 1. Load --env-file BEFORE YAML loading so S3_BUCKET, S3_PREFIX, and SYNC_MAX_AGE exist
    if args.env_file is not None:
        env_path = Path(args.env_file)
        if not env_path.is_file():
            print(
                f"ERROR: Specified env file not found: {env_path}",
                file=sys.stderr,
            )
            return EXIT_CONFIG_ERROR
        dotenv.load_dotenv(env_path, override=False)
    else:
        default_env = Path(".env")
        if default_env.is_file():
            dotenv.load_dotenv(default_env, override=False)

    # 2. Validate --max-age-override if provided
    max_age_override: str | None = None
    if args.max_age_override is not None:
        try:
            max_age_override = validate_duration(args.max_age_override, allow_zero=False)
        except ValueError as exc:
            print(
                f"ERROR: Invalid --max-age-override '{args.max_age_override}': {exc}",
                file=sys.stderr,
            )
            return EXIT_CONFIG_ERROR

    # 3. Load and validate YAML config
    config_path = Path(args.config)
    try:
        cfg = load_config(config_path)
    except (FileNotFoundError, ValueError, ValidationError, yaml.YAMLError, OSError) as exc:
        print(f"ERROR: Configuration invalid ({config_path}): {exc}", file=sys.stderr)
        return EXIT_CONFIG_ERROR

    # 4. Verify rclone binary
    try:
        ver_proc = subprocess.run(
            [cfg.global_.rclone_binary, "--version"],
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
        )
        if ver_proc.returncode != 0:
            print(
                f"ERROR: '{cfg.global_.rclone_binary} --version' exited with code {ver_proc.returncode}: {ver_proc.stderr.strip()}",
                file=sys.stderr,
            )
            return EXIT_DEPENDENCY_ERROR
    except (OSError, subprocess.SubprocessError) as exc:
        print(
            f"ERROR: Failed to invoke rclone binary '{cfg.global_.rclone_binary}': {exc}",
            file=sys.stderr,
        )
        return EXIT_DEPENDENCY_ERROR

    # 5. Validate-only exits early before checking runtime secrets/locks
    if args.validate_only:
        return EXIT_OK

    # 6. Verify AWS credentials (env keys or AWS CLI ~/.aws fallback; allow missing on --dry-run)
    has_env_aws = _has_aws_env_credentials(os.environ)
    has_cli_aws = _has_aws_cli_credentials(os.environ)
    if not has_env_aws and not has_cli_aws:
        if args.dry_run:
            print(
                "WARNING: No AWS env keys or AWS CLI (~/.aws) credentials found; "
                "continuing because --dry-run is enabled.",
                file=sys.stderr,
            )
        else:
            print(
                "ERROR: Missing AWS credentials: set AWS_ACCESS_KEY_ID and AWS_SECRET_ACCESS_KEY "
                "or configure AWS CLI (~/.aws/credentials or ~/.aws/config).",
                file=sys.stderr,
            )
            return EXIT_CONFIG_ERROR

    secrets_to_redact: list[str] = []
    for key in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN"):
        val = os.environ.get(key, "").strip()
        if val:
            secrets_to_redact.append(val)

    for target in cfg.targets:
        if not target.enabled:
            continue
        secrets_to_redact.append(target.password_obscured.get_secret_value())

    # 7. Verify log_dir exists / can be created and is writable
    log_dir = Path(cfg.global_.log_dir)
    try:
        log_dir.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=log_dir, prefix=".write_probe_", delete=True):
            pass
    except OSError as exc:
        print(
            f"ERROR: Log directory '{log_dir}' is not writable: {exc}",
            file=sys.stderr,
        )
        return EXIT_CONFIG_ERROR

    # 8. Acquire single-instance lock
    lock = SingleInstanceLock(Path(cfg.global_.lock_file))
    try:
        lock.acquire()
    except LockAlreadyHeldError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return EXIT_LOCK_HELD

    # 9. Run scheduler
    try:
        breaker = CircuitBreaker()
        runner = SubprocessRunner()
        audit = AuditLogger(
            log_dir=log_dir,
            run_id=uuid.uuid4().hex[:12],
            retention_days=cfg.global_.log_retention_days,
            secrets_to_redact=secrets_to_redact,
            tz_name=cfg.global_.timezone,
        )
        scheduler = SyncScheduler(
            config=cfg,
            runner=runner,
            audit=audit,
            circuit_breaker=breaker,
            dry_run=args.dry_run,
            run_once=args.once,
            max_age_override=max_age_override,
            base_env=os.environ,
        )
        scheduler.install_signal_handlers()
        return scheduler.run()
    finally:
        lock.release()


if __name__ == "__main__":
    sys.exit(main())
