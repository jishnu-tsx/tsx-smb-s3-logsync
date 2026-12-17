"""Crash-safe pending cycle state persistence and post-process-s3.sh orchestration."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import tempfile
import threading
import time
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import yaml

from log_sync.config import (
    AppConfig,
    GlobalConfig,
    S3Config,
    TargetConfig,
    duration_to_seconds,
)
from log_sync.runner import RunResult

_PASSTHROUGH_ENV_KEYS = (
    "PATH",
    "HOME",
    "TMPDIR",
    "TZ",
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
    "AWS_ENDPOINT_URL",
    "AWS_ENDPOINT_URL_S3",
    "SSL_CERT_FILE",
)


@dataclass(frozen=True)
class PostProcessResult:
    """Outcome of a single post-process-s3.sh invocation."""

    exit_code: int | None
    timed_out: bool
    cancelled: bool
    duration_sec: float
    stdout: str
    stderr: str


def default_post_process_script() -> Path:
    """Return the bundled post-process-s3.sh path alongside this package."""
    return Path(__file__).with_name("post-process-s3.sh")


def resolve_post_process_script(global_cfg: GlobalConfig) -> Path:
    """Resolve the configured or bundled post-process-s3.sh path."""
    if global_cfg.post_process_script:
        return Path(global_cfg.post_process_script)
    return default_post_process_script()


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    """Atomically write JSON to disk via temp file + os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=path.parent,
        prefix=f".{path.stem}.",
        suffix=".tmp",
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2, sort_keys=False)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def create_pending_cycle(
    *,
    pending_dir: Path,
    target: TargetConfig,
    s3_cfg: S3Config,
    global_cfg: GlobalConfig,
    subpath: str | None,
    max_age_override: str | None = None,
    now_utc: datetime | None = None,
) -> Path:
    """Write a durable pending-cycle JSON record BEFORE rclone copy executes."""
    started = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
    eff_max_age = target.effective_max_age(global_cfg, override=max_age_override)
    modified_after = started - timedelta(seconds=duration_to_seconds(eff_max_age))

    temp_source_full = target.build_s3_dest_path(s3_cfg, None)
    temp_cycle_full = target.build_s3_dest_path(s3_cfg, subpath)
    temp_bucket, temp_source_prefix = temp_source_full.split("/", 1)
    _, temp_cycle_prefix = temp_cycle_full.split("/", 1)

    stamp = started.strftime("%Y%m%dT%H%M%S%fZ")
    cycle_id = f"{stamp}_{target.name}_{uuid.uuid4().hex[:8]}"
    pending_path = pending_dir / f"{cycle_id}.json"

    record: dict[str, Any] = {
        "cycle_id": cycle_id,
        "state": "rclone_started",
        "target_name": target.name,
        "ip": target.ip,
        "subpath": subpath,
        "daily_append": target.daily_append,
        "layout": target.effective_layout,
        "date_format": target.date_format,
        "date_pattern": target.date_pattern,
        "plan_no": target.plan_no,
        "bay_no": target.bay_no,
        "side": target.side,
        "temp_bucket": temp_bucket,
        "temp_source_prefix": temp_source_prefix,
        "temp_cycle_prefix": temp_cycle_prefix,
        "actual_bucket": s3_cfg.effective_dest_bucket,
        "actual_prefix": s3_cfg.dest_prefix,
        "actual_destination_uri": s3_cfg.s3_destination_uri,
        "resolved_final_root": target.build_final_dest_root(s3_cfg),
        "modified_details": {
            "cycle_started_utc": started.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "effective_max_age": eff_max_age,
            "min_age": target.min_age,
            "modified_after_utc": modified_after.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "rclone_status": None,
            "rclone_finished_utc": None,
            "files_transferred": 0,
            "bytes_transferred": 0,
            "transferred_files": [],
        },
    }
    _atomic_write_json(pending_path, record)
    return pending_path


def mark_postprocess_pending(
    pending_path: Path,
    result: RunResult,
    finished_utc: datetime | None = None,
) -> None:
    """Update a pending-cycle record after rclone copy with transferred file details."""
    data = json.loads(pending_path.read_text(encoding="utf-8"))
    finished = (finished_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
    temp_cycle_prefix = str(data.get("temp_cycle_prefix", "")).rstrip("/")

    enriched_files: list[dict[str, Any]] = []
    for entry in result.transferred_files:
        rel_path = str(entry.get("path", "")).lstrip("/")
        if not rel_path:
            continue
        s3_key = f"{temp_cycle_prefix}/{rel_path}" if temp_cycle_prefix else rel_path
        enriched_files.append(
            {
                "path": rel_path,
                "s3_key": s3_key,
                "size": entry.get("size"),
                "modified_time": entry.get("modified_time"),
                "action": entry.get("action"),
            }
        )

    data["state"] = "postprocess_pending"
    mod = data.setdefault("modified_details", {})
    mod["rclone_status"] = result.status
    mod["rclone_finished_utc"] = finished.strftime("%Y-%m-%dT%H:%M:%SZ")
    mod["files_transferred"] = result.files_transferred
    mod["bytes_transferred"] = result.bytes_transferred
    mod["transferred_files"] = enriched_files
    _atomic_write_json(pending_path, data)


def remove_pending_cycle(pending_path: Path) -> None:
    """Remove a completed or idle pending-cycle record."""
    pending_path.unlink(missing_ok=True)


def list_pending_cycles(pending_dir: Path) -> list[Path]:
    """Return pending-cycle files ordered chronologically by filename."""
    if not pending_dir.is_dir():
        return []
    return sorted(
        p for p in pending_dir.iterdir()
        if p.is_file() and p.suffix == ".json" and not p.name.startswith(".")
    )


def build_post_process_env(
    *,
    s3_cfg: S3Config,
    global_cfg: GlobalConfig,
    base_env: Mapping[str, str],
) -> dict[str, str]:
    """Build sanitized environment variables for post-process-s3.sh."""
    env: dict[str, str] = {}
    for key in _PASSTHROUGH_ENV_KEYS:
        if key in base_env and base_env[key] != "":
            env[key] = base_env[key]

    env.setdefault("HOME", "/tmp")
    env.setdefault("TMPDIR", "/tmp")
    env["TIMEZONE"] = global_cfg.timezone
    env["S3_BUCKET"] = s3_cfg.bucket
    env["S3_SOURCE_BUCKET"] = s3_cfg.bucket
    env["S3_PREFIX"] = s3_cfg.prefix
    env["S3_REGION"] = s3_cfg.region
    env.setdefault("AWS_DEFAULT_REGION", s3_cfg.region)
    if s3_cfg.dest_prefix is not None:
        env["S3_DEST_BUCKET"] = s3_cfg.effective_dest_bucket
        env["S3_DEST_PREFIX"] = s3_cfg.dest_prefix
        if s3_cfg.s3_destination_uri is not None:
            env["S3_DESTINATION_URI"] = s3_cfg.s3_destination_uri
    if s3_cfg.endpoint:
        env["S3_ENDPOINT"] = s3_cfg.endpoint
    if global_cfg.ec2_metadata_disabled:
        env["AWS_EC2_METADATA_DISABLED"] = "true"
    return env


def materialize_config_yaml(config: AppConfig, target_dir: Path) -> Path:
    """Serialize AppConfig targets to a temporary YAML file when no config_path was provided."""
    target_dir.mkdir(parents=True, exist_ok=True)
    targets_dump: list[dict[str, Any]] = []
    for target in config.targets:
        d = target.model_dump(mode="python")
        d["password_obscured"] = target.password_obscured.get_secret_value()
        targets_dump.append(d)
    fd, tmp_name = tempfile.mkstemp(dir=target_dir, prefix=".runtime-targets-", suffix=".yaml")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            yaml.safe_dump({"targets": targets_dump}, fh, sort_keys=False)
        return tmp_path
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def _kill_pgid(pgid: int, proc: subprocess.Popen[str], grace_sec: float = 5.0) -> None:
    try:
        os.killpg(pgid, signal.SIGTERM)
    except OSError:
        return
    deadline = time.monotonic() + grace_sec
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            return
        time.sleep(0.05)
    try:
        os.killpg(pgid, signal.SIGKILL)
    except OSError:
        pass


def run_post_process_script(
    *,
    script_path: Path,
    config_path: Path,
    pending_path: Path,
    target_name: str,
    temp_source_prefix: str,
    temp_cycle_prefix: str,
    env: Mapping[str, str],
    timeout_sec: int,
    shutdown_event: threading.Event,
) -> PostProcessResult:
    """Run post-process-s3.sh for a single cycle or recovery record."""
    cmd_prefix = ["bash", str(script_path)] if script_path.suffix == ".sh" else [str(script_path)]
    argv = [
        *cmd_prefix,
        "--config",
        str(config_path),
        "--target",
        target_name,
        "--source-prefix",
        temp_source_prefix,
        "--list-prefix",
        temp_cycle_prefix,
        "--pending-file",
        str(pending_path),
    ]
    start_mono = time.monotonic()
    proc = subprocess.Popen(
        argv,
        env=dict(env),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    pgid = proc.pid
    stdout_chunks: list[str] = []
    stderr_chunks: list[str] = []

    def _drain(stream: Any, bucket: list[str]) -> None:
        if stream is None:
            return
        bucket.append(stream.read())

    t_out = threading.Thread(target=_drain, args=(proc.stdout, stdout_chunks), daemon=True)
    t_err = threading.Thread(target=_drain, args=(proc.stderr, stderr_chunks), daemon=True)
    t_out.start()
    t_err.start()

    timed_out = False
    cancelled = False
    try:
        while proc.poll() is None:
            if shutdown_event.is_set():
                cancelled = True
                _kill_pgid(pgid, proc)
                break
            if (time.monotonic() - start_mono) >= timeout_sec:
                timed_out = True
                _kill_pgid(pgid, proc)
                break
            time.sleep(0.05)
    finally:
        try:
            proc.wait(timeout=5.0)
        except subprocess.TimeoutExpired:
            _kill_pgid(pgid, proc, grace_sec=0.0)
            proc.wait(timeout=2.0)
        t_out.join(timeout=5.0)
        t_err.join(timeout=5.0)

    return PostProcessResult(
        exit_code=proc.returncode,
        timed_out=timed_out,
        cancelled=cancelled,
        duration_sec=round(time.monotonic() - start_mono, 3),
        stdout="".join(stdout_chunks).strip(),
        stderr="".join(stderr_chunks).strip(),
    )
