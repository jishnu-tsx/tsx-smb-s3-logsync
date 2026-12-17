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
from log_sync.postprocess import (
    build_post_process_env,
    create_pending_cycle,
    list_pending_cycles,
    mark_postprocess_pending,
    materialize_config_yaml,
    remove_pending_cycle,
    resolve_post_process_script,
    run_post_process_script,
)
from log_sync.runner import (
    CircuitBreaker,
    SubprocessRunner,
    build_copy_invocation,
    resolve_folder_subpaths,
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

    def __enter__(self) -> SingleInstanceLock:
        self.acquire()
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        self.release()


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
        config_path: Path | None = None,
    ) -> None:
        self.config = config
        self.runner = runner
        self.audit = audit
        self.circuit_breaker = circuit_breaker
        self.dry_run = dry_run
        self.run_once = run_once
        self.max_age_override = max_age_override
        self.base_env = dict(os.environ) if base_env is None else dict(base_env)
        self.config_path = config_path
        self._pending_dir = Path(self.config.global_.log_dir) / "pending"
        self._post_process_enabled = self.config.s3.dest_prefix is not None

        self.shutdown_event = threading.Event()
        self._state_lock = threading.Lock()
        self._enabled_targets = [t for t in config.targets if t.enabled]
        startup_ts = time.time()
        self._schedule: dict[str, dict[str, Any]] = {
            t.name: {"next_run_at": startup_ts, "is_running": False}
            for t in self._enabled_targets
        }
        self._active_ip_counts: dict[str, int] = {}
        self._verified_creds: set[tuple[str | None, str, str | None]] = set()
        self._in_flight_unverified_creds: set[tuple[str | None, str, str | None]] = set()
        self._idle_since: dict[str, float | None] = {}
        self._last_idle_alert: dict[str, float] = {}
        self._completed_once: set[str] = set()

    def _signal_handler(self, signum: int, frame: Any) -> None:
        # Signal handler MUST ONLY set shutdown_event (no locks, I/O, or sleeps).
        self.shutdown_event.set()

    def install_signal_handlers(self) -> None:
        """Install SIGINT and SIGTERM handlers."""
        signal.signal(signal.SIGINT, self._signal_handler)
        signal.signal(signal.SIGTERM, self._signal_handler)

    def _on_future_done(self, target_name: str, fut: Future[None]) -> None:
        if fut.cancelled():
            return
        exc = fut.exception()
        if exc is not None:
            print(
                f"ERROR: Uncaught worker exception for target '{target_name}': {exc}",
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
                t.name not in self._completed_once
                and not self.circuit_breaker.is_quarantined(t)
            ):
                return False
        return True

    def _resolve_config_file(self) -> tuple[Path, Path | None]:
        if self.config_path is not None:
            return (self.config_path, None)
        tmp_cfg = materialize_config_yaml(self.config, self._pending_dir)
        return (tmp_cfg, tmp_cfg)

    def _run_pending_file(self, pending_path: Path) -> bool:
        import json as _json

        try:
            payload = _json.loads(pending_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            print(
                f"ERROR: Cannot read pending cycle file '{pending_path}': {exc}",
                file=sys.stderr,
            )
            return False

        target_name = str(payload.get("target_name", "")).strip()
        temp_source_prefix = str(payload.get("temp_source_prefix", "")).strip()
        temp_cycle_prefix = str(payload.get("temp_cycle_prefix", "")).strip()
        if not target_name or not temp_source_prefix:
            print(
                f"ERROR: Pending cycle file '{pending_path}' is missing target_name or temp_source_prefix",
                file=sys.stderr,
            )
            return False

        known_targets = {t.name for t in self.config.targets}
        if target_name not in known_targets:
            print(
                f"WARNING: Skipping pending cycle '{pending_path}'; target '{target_name}' not in config.",
                file=sys.stderr,
            )
            return False

        script_path = resolve_post_process_script(self.config.global_)
        env = build_post_process_env(
            s3_cfg=self.config.s3,
            global_cfg=self.config.global_,
            base_env=self.base_env,
        )
        cfg_file, tmp_cfg = self._resolve_config_file()
        try:
            pp_res = run_post_process_script(
                script_path=script_path,
                config_path=cfg_file,
                pending_path=pending_path,
                target_name=target_name,
                temp_source_prefix=temp_source_prefix,
                temp_cycle_prefix=temp_cycle_prefix or temp_source_prefix,
                env=env,
                timeout_sec=self.config.global_.post_process_timeout_sec,
                shutdown_event=self.shutdown_event,
            )
        finally:
            if tmp_cfg is not None:
                tmp_cfg.unlink(missing_ok=True)

        if pp_res.exit_code == 0 and not pp_res.timed_out and not pp_res.cancelled:
            remove_pending_cycle(pending_path)
            out_msg = self.audit.redact(pp_res.stdout) if pp_res.stdout else "ok"
            print(
                f"INFO: Post-process succeeded for target '{target_name}' "
                f"({pp_res.duration_sec:.2f}s): {out_msg}",
                flush=True,
            )
            return True

        detail = self.audit.redact(pp_res.stderr or pp_res.stdout or f"exit={pp_res.exit_code}")
        print(
            f"ERROR: Post-process failed for target '{target_name}' "
            f"(pending={pending_path.name}, exit={pp_res.exit_code}, "
            f"timeout={pp_res.timed_out}, cancelled={pp_res.cancelled}): {detail}",
            file=sys.stderr,
        )
        return False

    def recover_pending_cycles(self, target_name: str | None = None) -> int:
        """Replay any uncompleted pending-cycle files from previous crashed or failed runs."""
        import json as _json

        recovered = 0
        for pending_path in list_pending_cycles(self._pending_dir):
            if self.shutdown_event.is_set() or self.circuit_breaker.is_tripped():
                break
            if target_name is not None:
                try:
                    data = _json.loads(pending_path.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    continue
                if data.get("target_name") != target_name:
                    continue
            if self._run_pending_file(pending_path):
                recovered += 1
        return recovered

    def run(self) -> int:
        """Run the polling scheduler until shutdown, circuit breaker trip, or --once completion."""
        target_names = ", ".join(t.name for t in self._enabled_targets)
        pp_info = (
            f"enabled (-> {self.config.s3.s3_destination_uri})"
            if self._post_process_enabled
            else "disabled (S3_DEST_PREFIX not set)"
        )
        print(
            f"INFO: log_sync started targets=[{target_names}] "
            f"dry_run={self.dry_run} once={self.run_once} "
            f"s3_prefix={self.config.s3.bucket}/{self.config.s3.prefix} "
            f"post_process={pp_info}",
            flush=True,
        )
        if self._post_process_enabled and not self.dry_run:
            self.recover_pending_cycles()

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
                    for target in self._enabled_targets:
                        if active_count >= self.config.global_.max_concurrent_targets:
                            break
                        if self.run_once and target.name in self._completed_once:
                            continue
                        st = self._schedule[target.name]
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
                        self._active_ip_counts[target.ip] = (
                            self._active_ip_counts.get(target.ip, 0) + 1
                        )
                        if cred not in self._verified_creds:
                            self._in_flight_unverified_creds.add(cred)
                        active_count += 1
                        to_submit.append(target)

                for target in to_submit:
                    fut = executor.submit(self._execute_target, target)
                    fut.add_done_callback(partial(self._on_future_done, target.name))

                with self._state_lock:
                    if self.run_once and self._all_once_finished_unlocked():
                        break

                self.shutdown_event.wait(timeout=self.config.global_.tick_interval_sec)
        finally:
            if self.circuit_breaker.is_tripped() or self.shutdown_event.is_set():
                self.runner.terminate_all_active()
            executor.shutdown(wait=True, cancel_futures=True)

        if self.circuit_breaker.is_tripped():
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

            if self._post_process_enabled and not self.dry_run:
                self.recover_pending_cycles(target_name=target.name)

            subpaths = resolve_folder_subpaths(
                target,
                datetime.now(timezone.utc),
                self.config.global_.timezone,
            )
            missing_is_idle = target.date_format is not None
            had_lockout = False
            all_idle = True

            for subpath in subpaths:
                if self.circuit_breaker.is_tripped() or self.shutdown_event.is_set():
                    break

                pending_path: Path | None = None
                if self._post_process_enabled and not self.dry_run:
                    pending_path = create_pending_cycle(
                        pending_dir=self._pending_dir,
                        target=target,
                        s3_cfg=self.config.s3,
                        global_cfg=self.config.global_,
                        subpath=subpath,
                        max_age_override=self.max_age_override,
                    )

                invocation = build_copy_invocation(
                    global_cfg=self.config.global_,
                    target=target,
                    s3_cfg=self.config.s3,
                    resolved_subpath=subpath,
                    dry_run=self.dry_run,
                    base_env=self.base_env,
                    max_age_override=self.max_age_override,
                )
                res = self.runner.execute(
                    invocation,
                    timeout_sec=target.timeout_sec,
                    missing_is_idle=missing_is_idle,
                    shutdown_event=self.shutdown_event,
                )

                folder_resolved = subpath if subpath is not None else target.smb_full_path
                try:
                    self.audit.log_event(
                        target_name=target.name,
                        folder_resolved=folder_resolved,
                        result=res,
                        invocation=invocation,
                    )
                except Exception as exc:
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

                if pending_path is not None:
                    nothing_transferred = (
                        res.status == "idle"
                        or (
                            res.status == "ok"
                            and res.files_transferred == 0
                            and not res.transferred_files
                        )
                        or (
                            res.status == "lockout"
                            and res.files_transferred == 0
                            and not res.transferred_files
                        )
                    )
                    if nothing_transferred:
                        remove_pending_cycle(pending_path)
                    else:
                        mark_postprocess_pending(pending_path, res)
                        if not self.shutdown_event.is_set():
                            self._run_pending_file(pending_path)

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
                if not had_lockout and not self.shutdown_event.is_set():
                    self._verified_creds.add(target.credential_key)

                now_ts = time.time()
                if missing_is_idle and all_idle and not had_lockout:
                    if self._idle_since.get(target.name) is None:
                        self._idle_since[target.name] = now_ts
                    idle_start = self._idle_since[target.name]
                    assert idle_start is not None
                    idle_threshold = self.config.global_.idle_alert_hours * 3600
                    if (now_ts - idle_start) >= idle_threshold:
                        last_alert = self._last_idle_alert.get(target.name, 0.0)
                        if (now_ts - last_alert) >= 6 * 3600:
                            self._last_idle_alert[target.name] = now_ts
                            print(
                                f"WARNING: target '{target.name}' has been continuously idle "
                                f"for > {self.config.global_.idle_alert_hours}h — verify smb_subpath/share",
                                file=sys.stderr,
                            )
                elif not all_idle:
                    self._idle_since[target.name] = None

                self._completed_once.add(target.name)
        finally:
            with self._state_lock:
                self._schedule[target.name]["is_running"] = False
                self._schedule[target.name]["next_run_at"] = (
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

    # 4b. Verify post-process script exists when S3_DEST_PREFIX is configured
    if cfg.s3.dest_prefix is not None:
        pp_script = resolve_post_process_script(cfg.global_)
        if not pp_script.is_file():
            print(
                f"ERROR: Post-process script not found: {pp_script}",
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
        secrets_to_redact.append(target.resolve_password_obscured().get_secret_value())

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
            config_path=config_path,
        )
        scheduler.install_signal_handlers()
        return scheduler.run()
    finally:
        lock.release()


if __name__ == "__main__":
    sys.exit(main())
