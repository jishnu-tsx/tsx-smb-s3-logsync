"""Folder resolution, rclone command/env builder, circuit breaker, and subprocess runner."""

from __future__ import annotations

import collections
import json
import os
import re
import signal
import socket
import struct
import subprocess
import threading
import time
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Literal
from zoneinfo import ZoneInfo

from pydantic import SecretStr

from log_sync.config import (
    FORBIDDEN_RCLONE_VERBS,
    RCLONE_EXIT_DIR_NOT_FOUND,
    STRFTIME_DIRECTIVE_RE,
    GlobalConfig,
    S3Config,
    TargetConfig,
    duration_to_seconds,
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


_SMB2_HEADER_STRUCT = struct.Struct("<4sHHIHHIIQIIQ16s")
_SMB2_NEG_REQ_STRUCT = struct.Struct("<HHHHI16sQ4H")
_SMB2_DIALECTS = (0x0202, 0x0210, 0x0300, 0x0302)
_FILETIME_EPOCH_DIFF = 11644473600
_FILETIME_TICKS_PER_SEC = 10_000_000


def _recv_exact(sock: socket.socket, n: int) -> bytes:
    """Read exactly n bytes from sock or raise EOFError."""
    chunks: list[bytes] = []
    remaining = n
    while remaining > 0:
        data = sock.recv(remaining)
        if not data:
            raise EOFError(f"Socket closed with {remaining} byte(s) remaining")
        chunks.append(data)
        remaining -= len(data)
    return b"".join(chunks)


def probe_smb_clock_skew(
    ip: str,
    port: int = 445,
    timeout_sec: float = 5.0,
) -> float | None:
    """Send a pre-auth SMB2 NEGOTIATE probe and return remote clock skew in seconds.

    Positive values indicate the remote host's UTC clock is ahead of the local
    collector's UTC clock. Fails open (returns None) on network errors, timeouts,
    malformed frames, non-zero SMB status, or zero FILETIME.
    """
    header = _SMB2_HEADER_STRUCT.pack(
        b"\xfeSMB",
        64,  # StructureSize
        0,   # CreditCharge
        0,   # Status
        0,   # Command: NEGOTIATE
        1,   # CreditRequest
        0,   # Flags
        0,   # NextCommand
        0,   # MessageId
        0,   # Reserved
        0,   # TreeId
        0,   # SessionId
        b"\x00" * 16,  # Signature
    )
    body = _SMB2_NEG_REQ_STRUCT.pack(
        36,  # StructureSize
        len(_SMB2_DIALECTS),
        1,   # SecurityMode (signing enabled)
        0,   # Reserved
        0,   # Capabilities
        uuid.uuid4().bytes,
        0,   # ClientStartTime
        *_SMB2_DIALECTS,
    )
    payload = header + body
    frame = struct.pack(">I", len(payload)) + payload

    try:
        with socket.create_connection((ip, port), timeout=timeout_sec) as sock:
            sock.settimeout(timeout_sec)
            t0 = time.time()
            sock.sendall(frame)
            nb_hdr = _recv_exact(sock, 4)
            msg_len = struct.unpack(">I", nb_hdr)[0] & 0x00FFFFFF
            if msg_len < 64 + 48 or msg_len > 65536:
                return None
            resp = _recv_exact(sock, msg_len)
            t1 = time.time()
    except (OSError, EOFError, struct.error, ValueError):
        return None

    if resp[0:4] != b"\xfeSMB":
        return None
    status = struct.unpack_from("<I", resp, 8)[0]
    command = struct.unpack_from("<H", resp, 12)[0]
    struct_size = struct.unpack_from("<H", resp, 64)[0]
    if status != 0 or command != 0 or struct_size != 65:
        return None

    filetime = struct.unpack_from("<Q", resp, 64 + 40)[0]
    if filetime == 0:
        return None

    remote_epoch = (filetime / _FILETIME_TICKS_PER_SEC) - _FILETIME_EPOCH_DIFF
    return round(remote_epoch - ((t0 + t1) / 2.0), 2)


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


_RCLONE_GLOB_SPECIAL_RE = re.compile(r"([\\*?\[\]{}])")
_SUBSECOND_TOKEN_RE = re.compile(r"(%%|%[-#_0^]?S|%f)")
_SUBFOLDER_CLOCK_SLACK = timedelta(minutes=2)
MAX_SUBFOLDER_FILTER_RULES = 1000


def _escape_rclone_glob(literal: str) -> str:
    """Escape rclone filter glob metacharacters so literals match verbatim."""
    return _RCLONE_GLOB_SPECIAL_RE.sub(r"\\\1", literal)


def _format_subfolder_stem(dt: datetime, fmt: str) -> str:
    """Render strftime format into an rclone glob stem with seconds wildcarded."""
    parts: list[str] = []
    for token in _SUBSECOND_TOKEN_RE.split(fmt):
        if not token:
            continue
        if token == "%%":
            parts.append("%")
        elif token in ("%S", "%0S", "%^S"):
            parts.append("[0-9][0-9]")
        elif token in ("%-S", "%#S", "%_S", "%f"):
            parts.append("*")
        else:
            parts.append(_escape_rclone_glob(dt.strftime(token)))
    return "".join(parts)


def _step_and_floor(dt: datetime, fmt: str) -> tuple[timedelta, datetime]:
    """Choose minute/hour/day step and floor dt to match subfolder_date_format."""
    directives = {
        m.group(1)[-1] for m in STRFTIME_DIRECTIVE_RE.finditer(fmt) if m.group(1)
    }
    if directives & {"M", "R"}:
        return timedelta(minutes=1), dt.replace(second=0, microsecond=0)
    if directives & {"H", "I"}:
        return timedelta(hours=1), dt.replace(minute=0, second=0, microsecond=0)
    return timedelta(days=1), dt.replace(hour=0, minute=0, second=0, microsecond=0)


def resolve_subfolder_filters(
    target: TargetConfig,
    now_utc: datetime,
    tz_name: str,
    eff_max_age: str,
    resolved_subpath: str | None = None,
) -> list[str] | None:
    """Build depth-1 folder-pruning rclone --filter rules for matching board subfolders.

    Returns:
        - ``None`` when depth-1 subfolder pruning is disabled (neither
          ``subfolder_prefixes`` nor ``subfolder_date_format`` is set, or an
          oversized backfill without ``subfolder_prefixes`` exceeds
          ``MAX_SUBFOLDER_FILTER_RULES``).
        - ``[]`` when pruning is active but ``resolved_subpath`` does not overlap
          any time bucket in the padded window (caller should skip this subpath).
        - A non-empty list of ``--filter`` strings ending with ``"- /*/"``.
    """
    if not target.subfolder_prefixes and not target.subfolder_date_format:
        return None

    escaped_prefixes = (
        [_escape_rclone_glob(p) for p in target.subfolder_prefixes]
        if target.subfolder_prefixes
        else ["*"]
    )

    if target.subfolder_date_format:
        fmt = target.subfolder_date_format
        tz = ZoneInfo(tz_name)
        max_age_td = timedelta(seconds=duration_to_seconds(eff_max_age))
        min_age_td = (
            timedelta(seconds=duration_to_seconds(target.min_age))
            if target.min_age is not None
            else timedelta(0)
        )

        # Compute bounds in UTC so DST transitions in tz_name cannot shift the window.
        start_local = (now_utc - max_age_td - _SUBFOLDER_CLOCK_SLACK).astimezone(tz)
        end_local = (now_utc - min_age_td + _SUBFOLDER_CLOCK_SLACK).astimezone(tz)
        step, start_floored = _step_and_floor(start_local, fmt)
        _, end_floored = _step_and_floor(end_local, fmt)

        stems: list[str] = []
        seen: set[str] = set()
        check_subpath = bool(target.date_format and resolved_subpath is not None)

        if step == timedelta(days=1):
            # Step by local calendar date so 23-hour DST spring-forward days are never skipped.
            cur_date = start_floored.date()
            end_date = max(cur_date, end_floored.date())
            while cur_date <= end_date:
                cur_local = datetime(cur_date.year, cur_date.month, cur_date.day, tzinfo=tz)
                if not check_subpath or (
                    normalize_rel_path(cur_local.strftime(target.date_format)) == resolved_subpath  # type: ignore[arg-type]
                ):
                    stem = _format_subfolder_stem(cur_local, fmt)
                    if stem not in seen:
                        seen.add(stem)
                        stems.append(stem)
                cur_date += timedelta(days=1)
        else:
            cur_utc = start_floored.astimezone(timezone.utc)
            end_utc = max(cur_utc, end_floored.astimezone(timezone.utc))
            while cur_utc <= end_utc:
                cur_local = cur_utc.astimezone(tz)
                if not check_subpath or (
                    normalize_rel_path(cur_local.strftime(target.date_format)) == resolved_subpath  # type: ignore[arg-type]
                ):
                    stem = _format_subfolder_stem(cur_local, fmt)
                    if stem not in seen:
                        seen.add(stem)
                        stems.append(stem)
                cur_utc += step

        if not stems:
            return []

        if len(escaped_prefixes) * len(stems) * 2 > MAX_SUBFOLDER_FILTER_RULES:
            if target.subfolder_prefixes and len(escaped_prefixes) * 2 <= MAX_SUBFOLDER_FILTER_RULES:
                stems = [""]
            else:
                return None
    else:
        if len(escaped_prefixes) * 2 > MAX_SUBFOLDER_FILTER_RULES:
            return None
        stems = [""]

    if not target.file_extensions:
        ext_glob = "*"
    elif len(target.file_extensions) == 1:
        ext_glob = f"*.{target.file_extensions[0]}"
    else:
        ext_glob = "*.{" + ",".join(target.file_extensions) + "}"

    rules: list[str] = []
    for ep in escaped_prefixes:
        for stem in stems:
            # Collapse unescaped consecutive '*' (e.g. from %f/%-S or ep='*') so we
            # never accidentally emit '**' which matches across '/' boundaries.
            full_stem = re.sub(r"(?<!\\)\*{2,}", "*", f"{ep}{stem}*")
            # Directory rule lets rclone descend into matching depth-1 folders.
            rules.append(f"+ /{full_stem}/")
            # File rule MUST precede `- /*/` because rclone compiles `- /*/`
            # into both a directory filter and a file filter (`- ^[^/]*/.*$`).
            rules.append(f"+ /{full_stem}/{ext_glob}")
    rules.append("- /*/")
    return rules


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
    max_age: str
    min_age: str | None
    daily_append: bool

    @property
    def redacted_argv(self) -> list[str]:
        """Expose argv for AuditLogger without duplicating storage."""
        return self.argv


def build_rclone_env(
    target: TargetConfig,
    s3_cfg: S3Config,
    global_cfg: GlobalConfig,
    base_env: Mapping[str, str],
    password_obscured: SecretStr,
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

    return env


def build_copy_invocation(
    global_cfg: GlobalConfig,
    target: TargetConfig,
    s3_cfg: S3Config,
    resolved_subpath: str | None,
    dry_run: bool,
    base_env: Mapping[str, str],
    max_age_override: str | None = None,
    now_utc: datetime | None = None,
) -> RcloneInvocation:
    """Build a verified, mode-aware `rclone copy` invocation."""
    pw = target.password_obscured
    src_sub = (
        f"{target.smb_full_path}/{resolved_subpath}"
        if resolved_subpath
        else target.smb_full_path
    )
    source_uri = f"src:{src_sub}"
    dest_uri = f"dst:{target.build_s3_dest_path(s3_cfg, resolved_subpath)}"
    eff_max_age = target.effective_max_age(global_cfg, override=max_age_override)

    subfolder_filters = resolve_subfolder_filters(
        target=target,
        now_utc=now_utc if now_utc is not None else datetime.now(timezone.utc),
        tz_name=global_cfg.timezone,
        eff_max_age=eff_max_age,
        resolved_subpath=resolved_subpath,
    )
    if subfolder_filters is not None and len(subfolder_filters) == 0:
        raise ValueError(
            f"Target '{target.name}' has no matching subfolder window for subpath '{resolved_subpath}'"
        )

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
    elif subfolder_filters:
        argv.extend([
            "--no-traverse",
            "--update",
            "--use-server-modtime",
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
    if subfolder_filters:
        for rule in subfolder_filters:
            argv.extend(["--filter", rule])
    else:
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
    elif subfolder_filters:
        assert target.max_depth != 1
        assert "- /*/" in argv
        assert "--no-traverse" in argv
        assert "--fast-list" not in argv
        assert "--update" in argv and "--use-server-modtime" in argv
    else:
        assert "--no-traverse" not in argv
        assert "--update" in argv and "--use-server-modtime" in argv
        if target.max_depth != 1:
            assert "--fast-list" in argv
    assert f"/{target.side}/{target.name}/" in dest_uri
    assert pw.get_secret_value() not in " ".join(argv)

    env = build_rclone_env(
        target=target,
        s3_cfg=s3_cfg,
        global_cfg=global_cfg,
        base_env=base_env,
        password_obscured=pw,
    )

    return RcloneInvocation(
        argv=argv,
        env=env,
        max_age=eff_max_age,
        min_age=target.min_age,
        daily_append=target.daily_append,
    )


@dataclass
class RunResult:
    """Structured outcome of a single rclone subprocess execution."""

    status: Literal["ok", "idle", "error", "timeout", "lockout", "cancelled", "clock_skew"]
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

        status: Literal["ok", "idle", "error", "timeout", "lockout", "cancelled", "clock_skew"]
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
