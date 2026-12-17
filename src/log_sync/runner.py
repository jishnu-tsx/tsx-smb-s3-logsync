"""Folder resolution, rclone command/env builder, circuit breaker, and subprocess runner."""

from __future__ import annotations

import collections
import json
import os
import re
import signal
import subprocess
import threading
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Literal
from zoneinfo import ZoneInfo

from pydantic import SecretStr

from log_sync.config import (
    FORBIDDEN_RCLONE_VERBS,
    RCLONE_EXIT_DIR_NOT_FOUND,
    GlobalConfig,
    S3Config,
    TargetConfig,
    normalize_rel_path,
)

SMB_NT_LOCKOUT_RE = re.compile(
    r"(?:STATUS_ACCOUNT_LOCKED_OUT|NT_STATUS_ACCOUNT_LOCKED_OUT|0xc0000234"
    r"|STATUS_LOGON_FAILURE|NT_STATUS_LOGON_FAILURE|0xc000006d"
    r"|STATUS_WRONG_PASSWORD|0xc000006a"
    r"|STATUS_PASSWORD_EXPIRED|0xc0000071"
    r"|STATUS_ACCOUNT_DISABLED|0xc0000072"
    r"|STATUS_ACCOUNT_RESTRICTION|0xc000006e"
    r"|The attempted logon is invalid"
    r"|bad username or authentication information"
    r"|referenced account is currently locked out"
    r"|referenced account is currently disabled"
    r"|user account password has expired"
    r"|user account restriction has prevented successful authentication"
    r"|value provided as the current password is not correct"
    r"|not allowed to authenticate to the machine)",
    re.IGNORECASE,
)

GENERIC_SMB_AUTH_RE = re.compile(
    r"(?:account\s+(?:is\s+)?locked|logon\s+failure|authentication\s+failed"
    r"|bad\s+password|wrong\s+password|invalid\s+password|bad\s+username)",
    re.IGNORECASE,
)

SMB_CONTEXT_RE = re.compile(
    r"\b(?:smb|ntlm|src:|session\s+setup|smb2)\b",
    re.IGNORECASE,
)

S3_ERROR_EXCLUSION_RE = re.compile(
    r"(?:InvalidAccessKeyId|SignatureDoesNotMatch|AccessDenied|ExpiredToken"
    r"|RequestTimeTooSkewed|s3\s+bucket|dst:)",
    re.IGNORECASE,
)

MISSING_DIR_RE = re.compile(
    r"(?:directory\s+not\s+found|STATUS_OBJECT_NAME_NOT_FOUND"
    r"|STATUS_OBJECT_PATH_NOT_FOUND|0xc0000034|0xc000003a"
    r"|no\s+such\s+file\s+or\s+directory|doesn't\s+exist)",
    re.IGNORECASE,
)

_NON_JSON_ERROR_RE = re.compile(
    r"(?:Failed to |Fatal error:|STATUS_[A-Z0-9_]+|0xc0000[0-9a-f]+)",
    re.IGNORECASE,
)

_ALLOWLISTED_ENV_KEYS = (
    "PATH",
    "HOME",
    "TMPDIR",
    "TZ",
    "XDG_CACHE_HOME",
    "XDG_CONFIG_HOME",
    "RCLONE_TEMP_DIR",
    "AWS_ACCESS_KEY_ID",
    "AWS_SECRET_ACCESS_KEY",
    "AWS_SESSION_TOKEN",
    "AWS_PROFILE",
    "AWS_DEFAULT_PROFILE",
    "AWS_SHARED_CREDENTIALS_FILE",
    "AWS_CONFIG_FILE",
    "AWS_REGION",
    "AWS_DEFAULT_REGION",
    "AWS_SDK_LOAD_CONFIG",
    "SSL_CERT_FILE",
)


def detect_lockout_error(text: str, *, is_error_level: bool = True) -> str | None:
    """Detect SMB/AD authentication lockout errors without false positives on filenames or S3."""
    if not is_error_level or not text:
        return None
    nt_match = SMB_NT_LOCKOUT_RE.search(text)
    if nt_match:
        return nt_match.group(0)
    if S3_ERROR_EXCLUSION_RE.search(text):
        return None
    if SMB_CONTEXT_RE.search(text):
        generic_match = GENERIC_SMB_AUTH_RE.search(text)
        if generic_match:
            return generic_match.group(0)
    return None


class CircuitBreaker:
    """Credential-scoped AD lockout / local-account quarantine circuit breaker."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._global_event = threading.Event()
        self._global_target: str | None = None
        self._global_reason: str | None = None
        self._quarantined_creds: dict[
            tuple[str | None, str, str | None], tuple[str, str]
        ] = {}

    def trip(self, target: TargetConfig, reason: str) -> bool:
        """Trip global breaker for domain accounts, or quarantine local account only.

        Returns True when global shutdown is required, False for local quarantine.
        """
        with self._lock:
            if target.domain is not None:
                if not self._global_event.is_set():
                    self._global_target = target.name
                    self._global_reason = reason
                    self._global_event.set()
                return True
            self._quarantined_creds.setdefault(
                target.credential_key, (target.name, reason)
            )
            return False

    def is_tripped(self) -> bool:
        """Return True if the global AD lockout breaker has tripped."""
        return self._global_event.is_set()

    def is_quarantined(self, target: TargetConfig) -> bool:
        """Return True if a local-account target has been quarantined."""
        with self._lock:
            return target.credential_key in self._quarantined_creds

    def trip_info(self) -> tuple[str | None, str | None]:
        """Return (target_name, reason) for a global breaker trip."""
        with self._lock:
            return (self._global_target, self._global_reason)


def resolve_folder_subpaths(
    target: TargetConfig,
    now_utc: datetime,
    tz_name: str,
) -> list[str | None]:
    """Resolve current (and optional rollover-window previous) dated subfolders."""
    if not target.date_format:
        return [None]
    tz = ZoneInfo(tz_name)
    curr = normalize_rel_path(now_utc.astimezone(tz).strftime(target.date_format))
    if target.rollover_window_min <= 0:
        return [curr]
    prev_dt = now_utc - timedelta(minutes=target.rollover_window_min)
    prev = normalize_rel_path(prev_dt.astimezone(tz).strftime(target.date_format))
    return list(dict.fromkeys([prev, curr]))


@dataclass(frozen=True)
class RcloneInvocation:
    """Immutable specification of a single rclone copy execution."""

    argv: list[str]
    env: dict[str, str]
    redacted_argv: list[str]
    source_uri: str
    dest_uri: str
    max_age: str
    min_age: str | None
    daily_append: bool


def build_rclone_env(
    target: TargetConfig,
    s3_cfg: S3Config,
    global_cfg: GlobalConfig,
    base_env: Mapping[str, str],
    password_obscured: SecretStr,
    env_overrides: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Build a minimal, read-only-rootfs-safe environment for rclone."""
    env: dict[str, str] = {}
    for key in _ALLOWLISTED_ENV_KEYS:
        if key in base_env:
            env[key] = base_env[key]

    env.setdefault("HOME", "/tmp")
    env.setdefault("XDG_CACHE_HOME", "/tmp/rclone-cache")
    env.setdefault("XDG_CONFIG_HOME", "/tmp/rclone-config")
    env.setdefault("RCLONE_TEMP_DIR", "/tmp")

    if global_cfg.ec2_metadata_disabled:
        env["AWS_EC2_METADATA_DISABLED"] = "true"
    if not env.get("AWS_ACCESS_KEY_ID") or not env.get("AWS_SECRET_ACCESS_KEY"):
        env.setdefault("AWS_SDK_LOAD_CONFIG", "true")

    # SMB source remote ("src")
    env["RCLONE_CONFIG_SRC_TYPE"] = "smb"
    env["RCLONE_CONFIG_SRC_HOST"] = target.ip
    env["RCLONE_CONFIG_SRC_PORT"] = str(target.port)
    env["RCLONE_CONFIG_SRC_USER"] = target.username
    env["RCLONE_CONFIG_SRC_PASS"] = password_obscured.get_secret_value()
    env["RCLONE_CONFIG_SRC_IDLE_TIMEOUT"] = f"{target.idle_timeout_sec}s"
    if target.domain:
        env["RCLONE_CONFIG_SRC_DOMAIN"] = target.domain

    # S3 destination remote ("dst")
    env["RCLONE_CONFIG_DST_TYPE"] = "s3"
    env["RCLONE_CONFIG_DST_PROVIDER"] = s3_cfg.provider
    env["RCLONE_CONFIG_DST_ENV_AUTH"] = "true"
    env["RCLONE_CONFIG_DST_REGION"] = s3_cfg.region
    env["RCLONE_CONFIG_DST_NO_CHECK_BUCKET"] = "true"
    if s3_cfg.endpoint:
        env["RCLONE_CONFIG_DST_ENDPOINT"] = s3_cfg.endpoint
        env["RCLONE_CONFIG_DST_FORCE_PATH_STYLE"] = "true"

    if env_overrides:
        env.update(env_overrides)
    return env


def build_copy_invocation(
    global_cfg: GlobalConfig,
    target: TargetConfig,
    s3_cfg: S3Config,
    resolved_subpath: str | None,
    dry_run: bool,
    base_env: Mapping[str, str],
    password_obscured: SecretStr | None = None,
    max_age_override: str | None = None,
    source_override: str | None = None,
    dest_override: str | None = None,
    env_overrides: Mapping[str, str] | None = None,
) -> RcloneInvocation:
    """Build a verified, mode-aware `rclone copy` invocation."""
    pw = password_obscured or target.resolve_password_obscured(base_env)
    src_sub = (
        f"{target.smb_full_path}/{resolved_subpath}"
        if resolved_subpath
        else target.smb_full_path
    )
    source_uri = source_override or f"src:{src_sub}"
    dest_uri = dest_override or f"dst:{target.build_s3_dest_path(s3_cfg, resolved_subpath)}"
    eff_max_age = target.effective_max_age(global_cfg, override=max_age_override)

    argv: list[str] = [
        global_cfg.rclone_binary,
        "copy",
        source_uri,
        dest_uri,
        "--config",
        os.devnull,
        "--ignore-case",
        "--max-age",
        eff_max_age,
        "--bwlimit",
        target.bwlimit,
        "--transfers",
        str(target.transfers),
        "--checkers",
        str(target.checkers),
        "--contimeout",
        f"{target.contimeout_sec}s",
        "--timeout",
        f"{target.idle_timeout_sec}s",
        "--retries",
        "1",
        "--low-level-retries",
        "1",
        "--stats",
        "24h",
        "--stats-one-line",
        "--stats-log-level",
        "NOTICE",
        "--use-json-log",
        "--log-level",
        "INFO",
    ]

    if target.daily_append:
        argv.extend([
            "--no-traverse",
            "--s3-upload-cutoff",
            "0",
            "--ignore-size",
        ])
    else:
        argv.extend([
            "--update",
            "--use-server-modtime",
        ])
        if target.max_depth != 1:
            argv.append("--fast-list")

    if target.min_age is not None:
        argv.extend(["--min-age", target.min_age])
    if target.max_depth is not None:
        argv.extend(["--max-depth", str(target.max_depth)])

    for pattern in target.exclude_patterns:
        argv.extend(["--filter", f"- {pattern}"])
    for ext in target.file_extensions:
        argv.extend(["--filter", f"+ *.{ext}"])
    argv.extend(["--filter", "- *"])

    if dry_run:
        argv.append("--dry-run")

    # Mandatory runtime safety assertions
    assert argv[1] == "copy" and argv[1] not in FORBIDDEN_RCLONE_VERBS
    assert "--bwlimit" in argv
    assert "--low-level-retries" in argv and argv[argv.index("--low-level-retries") + 1] == "1"
    assert "--stats" in argv and argv[argv.index("--stats") + 1] == "24h"
    assert "--include" not in argv and "--exclude" not in argv
    if target.daily_append:
        assert "--no-traverse" in argv
        assert "--s3-upload-cutoff" in argv and argv[argv.index("--s3-upload-cutoff") + 1] == "0"
        assert "--ignore-size" in argv
        assert "--min-age" not in argv
    else:
        assert "--no-traverse" not in argv
        assert "--update" in argv and "--use-server-modtime" in argv
        if target.max_depth != 1:
            assert "--fast-list" in argv
    if dest_override is None:
        assert f"/{target.name}/" in dest_uri
    assert pw.get_secret_value() not in " ".join(argv)

    env = build_rclone_env(
        target=target,
        s3_cfg=s3_cfg,
        global_cfg=global_cfg,
        base_env=base_env,
        password_obscured=pw,
        env_overrides=env_overrides,
    )

    return RcloneInvocation(
        argv=argv,
        env=env,
        redacted_argv=list(argv),
        source_uri=source_uri,
        dest_uri=dest_uri,
        max_age=eff_max_age,
        min_age=target.min_age,
        daily_append=target.daily_append,
    )


@dataclass
class RunResult:
    """Structured outcome of a single rclone subprocess execution."""

    status: Literal["ok", "idle", "error", "timeout", "lockout", "cancelled"]
    exit_code: int | None
    duration_sec: float
    files_transferred: int
    bytes_transferred: int
    errors: int
    error_summary: str
    lockout_match: str | None
    raw_stderr_tail: list[str]
    transferred_files: list[dict[str, Any]] = field(default_factory=list)


class SubprocessRunner:
    """Deadlock-free streaming rclone subprocess runner with process-group reaping."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._active_pgids: set[int] = set()

    @staticmethod
    def _signal_pgid(pgid: int, sig: int) -> bool:
        """Send signal to process group; return False if process group no longer exists."""
        try:
            os.killpg(pgid, sig)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return False

    def _kill_pgid(
        self,
        pgid: int,
        grace_sec: float = 5.0,
        proc: subprocess.Popen[str] | None = None,
    ) -> None:
        """Terminate a process group with SIGTERM, escalating to SIGKILL after grace_sec."""
        if grace_sec > 0:
            if not self._signal_pgid(pgid, signal.SIGTERM):
                return
            deadline = time.monotonic() + grace_sec
            while time.monotonic() < deadline:
                if proc is not None:
                    proc.poll()
                if not self._signal_pgid(pgid, 0):
                    return
                time.sleep(0.05)
        self._signal_pgid(pgid, signal.SIGKILL)

    def terminate_all_active(self, grace_sec: float = 5.0) -> None:
        """Terminate all active child process groups without holding self._lock while waiting."""
        with self._lock:
            pgids = list(self._active_pgids)
        if not pgids:
            return

        survivors: list[int] = []
        for pgid in pgids:
            if self._signal_pgid(pgid, signal.SIGTERM):
                survivors.append(pgid)

        if grace_sec > 0 and survivors:
            deadline = time.monotonic() + grace_sec
            while survivors and time.monotonic() < deadline:
                survivors = [p for p in survivors if self._signal_pgid(p, 0)]
                if survivors:
                    time.sleep(0.1)

        for pgid in survivors:
            self._signal_pgid(pgid, signal.SIGKILL)

    def execute(
        self,
        invocation: RcloneInvocation,
        timeout_sec: int,
        missing_is_idle: bool,
        shutdown_event: threading.Event,
    ) -> RunResult:
        """Run an invocation, streaming stdout/stderr to prevent deadlocks."""
        start_mono = time.monotonic()
        proc = subprocess.Popen(
            invocation.argv,
            env=invocation.env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
            start_new_session=True,
        )
        pgid = proc.pid
        with self._lock:
            self._active_pgids.add(pgid)

        stderr_tail: collections.deque[str] = collections.deque(maxlen=20)
        stats_lock = threading.Lock()
        transfers = 0
        bytes_transferred = 0
        errors = 0
        error_messages: list[str] = []
        non_missing_error_messages: list[str] = []
        transferred_files: list[dict[str, Any]] = []
        lockout_match: str | None = None
        live_lockout_event = threading.Event()
        cancelled = False
        timed_out = False

        def _record_lockout(match_val: str | None) -> None:
            nonlocal lockout_match
            if match_val:
                with stats_lock:
                    if lockout_match is None:
                        lockout_match = match_val
                live_lockout_event.set()

        def _read_stderr() -> None:
            nonlocal transfers, bytes_transferred, errors
            assert proc.stderr is not None
            for raw_line in proc.stderr:
                line = raw_line.rstrip("\r\n")
                stderr_tail.append(line)
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    if _NON_JSON_ERROR_RE.search(line):
                        _record_lockout(detect_lockout_error(line, is_error_level=True))
                        with stats_lock:
                            error_messages.append(line)
                            if not MISSING_DIR_RE.search(line):
                                non_missing_error_messages.append(line)
                    continue

                if not isinstance(obj, dict):
                    continue

                stats_obj = obj.get("stats")
                if isinstance(stats_obj, dict):
                    with stats_lock:
                        transfers = int(stats_obj.get("transfers", transfers))
                        bytes_transferred = int(stats_obj.get("bytes", bytes_transferred))
                        errors = int(stats_obj.get("errors", errors))

                level = str(obj.get("level", "")).lower()
                if level == "info":
                    msg = str(obj.get("msg", "") or "")
                    obj_path = obj.get("object")
                    if isinstance(obj_path, str) and obj_path and msg.startswith("Copied"):
                        with stats_lock:
                            transferred_files.append(
                                {
                                    "path": obj_path,
                                    "size": obj.get("size"),
                                    "modified_time": obj.get("time"),
                                    "action": msg,
                                }
                            )
                elif level in ("error", "critical"):
                    msg = str(obj.get("msg", "") or "")
                    err_field = str(obj.get("error", "") or "")
                    err_text = f"{msg} {err_field}".strip()
                    _record_lockout(detect_lockout_error(err_text, is_error_level=True))
                    summary_item = msg or err_field or line
                    with stats_lock:
                        error_messages.append(summary_item)
                        if not MISSING_DIR_RE.search(err_text):
                            non_missing_error_messages.append(summary_item)

        def _read_stdout() -> None:
            assert proc.stdout is not None
            for raw_line in proc.stdout:
                line = raw_line.rstrip("\r\n")
                if not line:
                    continue
                if _NON_JSON_ERROR_RE.search(line):
                    _record_lockout(detect_lockout_error(line, is_error_level=True))

        stderr_thread = threading.Thread(target=_read_stderr, daemon=True)
        stdout_thread = threading.Thread(target=_read_stdout, daemon=True)
        stderr_thread.start()
        stdout_thread.start()

        try:
            while proc.poll() is None:
                if live_lockout_event.is_set():
                    self._kill_pgid(pgid, grace_sec=2.0, proc=proc)
                    break
                if shutdown_event.is_set():
                    cancelled = True
                    self._kill_pgid(pgid, grace_sec=5.0, proc=proc)
                    break
                if (time.monotonic() - start_mono) >= timeout_sec:
                    timed_out = True
                    self._kill_pgid(pgid, grace_sec=5.0, proc=proc)
                    break
                time.sleep(0.05)
        finally:
            with self._lock:
                self._active_pgids.discard(pgid)
            try:
                proc.wait(timeout=5.0)
            except subprocess.TimeoutExpired:
                self._kill_pgid(pgid, grace_sec=0.0, proc=proc)
                try:
                    proc.wait(timeout=2.0)
                except subprocess.TimeoutExpired:
                    pass
            stderr_thread.join(timeout=5.0)
            stdout_thread.join(timeout=5.0)

        duration_sec = round(time.monotonic() - start_mono, 3)
        exit_code = proc.returncode
        if (
            not cancelled
            and not timed_out
            and not live_lockout_event.is_set()
            and shutdown_event.is_set()
            and exit_code not in (0, None)
        ):
            cancelled = True

        with stats_lock:
            final_lockout = lockout_match
            final_transfers = transfers
            final_bytes = bytes_transferred
            final_errors = errors
            final_error_msgs = list(error_messages)
            final_non_missing = list(non_missing_error_messages)
            final_transferred = list(transferred_files)

        error_summary = "; ".join(final_error_msgs)
        if not error_summary and exit_code not in (0, None):
            error_summary = f"rclone exited with code {exit_code}"

        status: Literal["ok", "idle", "error", "timeout", "lockout", "cancelled"]
        if final_lockout is not None:
            status = "lockout"
        elif cancelled:
            status = "cancelled"
        elif timed_out:
            status = "timeout"
        elif exit_code == 0 and final_errors == 0 and len(final_non_missing) == 0:
            status = "ok"
        elif (
            missing_is_idle
            and exit_code == RCLONE_EXIT_DIR_NOT_FOUND
            and final_transfers == 0
            and len(final_non_missing) == 0
        ):
            status = "idle"
            final_errors = 0
            error_summary = ""
        else:
            status = "error"

        return RunResult(
            status=status,
            exit_code=exit_code,
            duration_sec=duration_sec,
            files_transferred=final_transfers,
            bytes_transferred=final_bytes,
            errors=final_errors,
            error_summary=error_summary,
            lockout_match=final_lockout,
            raw_stderr_tail=list(stderr_tail),
            transferred_files=final_transferred,
        )
