"""Shared pytest fixtures and sample configuration builders."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from log_sync.config import AppConfig, GlobalConfig, S3Config, TargetConfig


@pytest.fixture(autouse=True)
def _default_s3_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Provide default S3/global env vars so unit tests run isolated from host env."""
    monkeypatch.setenv("S3_BUCKET", "plant-raw-logs")
    monkeypatch.setenv("S3_PREFIX", "production/line1")
    monkeypatch.setenv("S3_REGION", "ap-south-1")
    for key in (
        "S3_DEST_PREFIX",
        "S3_DEST_BUCKET",
        "S3_DESTINATION_URI",
        "POST_PROCESS_SCRIPT",
        "POST_PROCESS_TIMEOUT_SEC",
        "TIMEZONE",
        "SYNC_MAX_AGE",
        "MAX_CONCURRENT_TARGETS",
        "MAX_CONCURRENT_PER_IP",
        "TICK_INTERVAL_SEC",
        "LOCK_FILE",
        "LOG_DIR",
        "LOG_RETENTION_DAYS",
        "IDLE_ALERT_HOURS",
        "RCLONE_BINARY",
        "EC2_METADATA_DISABLED",
    ):
        monkeypatch.delenv(key, raising=False)


def make_global_dict(**overrides: Any) -> dict[str, Any]:
    """Return a valid global config dictionary with optional overrides."""
    base: dict[str, Any] = {
        "timezone": "Asia/Kolkata",
        "max_age": None,
        "max_concurrent_targets": 2,
        "max_concurrent_per_ip": 1,
        "tick_interval_sec": 0.1,
        "lock_file": "/tmp/test-sync.lock",
        "log_dir": "/tmp/test-logs",
        "log_retention_days": 30,
        "idle_alert_hours": 24,
        "rclone_binary": "rclone",
        "ec2_metadata_disabled": True,
    }
    base.update(overrides)
    return base


def make_s3_dict(**overrides: Any) -> dict[str, Any]:
    """Return a valid S3 config dictionary with optional overrides."""
    base: dict[str, Any] = {
        "bucket": "plant-raw-logs",
        "prefix": "production/line1",
        "region": "ap-south-1",
        "provider": "AWS",
        "endpoint": None,
    }
    base.update(overrides)
    return base


def make_target_dict(**overrides: Any) -> dict[str, Any]:
    """Return a valid target config dictionary with optional overrides."""
    base: dict[str, Any] = {
        "name": "spi_line1_01",
        "enabled": True,
        "daily_append": False,
        "ip": "10.10.1.11",
        "port": 445,
        "domain": "FACTORY",
        "username": "svc_logsync",
        "password_obscured": "OBSCURED_SECRET_VALUE",
        "smb_share": "LogsShare",
        "smb_subpath": "reports/output",
        "date_format": None,
        "rollover_window_min": 0,
        "max_depth": 1,
        "file_extensions": ["xml", "csv"],
        "exclude_patterns": [],
        "polling_interval_sec": 300,
        "max_age": None,
        "min_age": "90s",
        "bwlimit": "4M",
        "transfers": 2,
        "checkers": 4,
        "contimeout_sec": 15,
        "idle_timeout_sec": 60,
        "timeout_sec": 180,
    }
    base.update(overrides)
    return base


def make_app_config(
    *,
    global_overrides: dict[str, Any] | None = None,
    s3_overrides: dict[str, Any] | None = None,
    targets: list[dict[str, Any]] | None = None,
    tmp_path: Path | None = None,
) -> AppConfig:
    """Build a validated AppConfig for tests."""
    g_over = dict(global_overrides or {})
    if tmp_path is not None:
        g_over.setdefault("lock_file", str(tmp_path / ".sync.lock"))
        g_over.setdefault("log_dir", str(tmp_path / "logs"))
    data = {
        "targets": targets if targets is not None else [make_target_dict()],
    }
    cfg = AppConfig.model_validate(data)
    cfg.global_ = GlobalConfig.model_validate(make_global_dict(**g_over))
    if s3_overrides:
        cfg.s3 = S3Config.model_validate(make_s3_dict(**s3_overrides))
    return cfg


@pytest.fixture
def sample_global() -> GlobalConfig:
    """Return a sample GlobalConfig."""
    return GlobalConfig.model_validate(make_global_dict())


@pytest.fixture
def sample_s3() -> S3Config:
    """Return a sample S3Config."""
    return S3Config.model_validate(make_s3_dict())


@pytest.fixture
def sample_target() -> TargetConfig:
    """Return a sample TargetConfig."""
    return TargetConfig.model_validate(make_target_dict())
