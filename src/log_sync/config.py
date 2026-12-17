"""Configuration schema, validation, and environment/YAML loading."""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from datetime import datetime
from pathlib import Path
from typing import Any, Literal
from zoneinfo import ZoneInfo

import yaml
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    field_validator,
    model_validator,
)

EXIT_OK = 0
EXIT_CONFIG_ERROR = 10
EXIT_LOCK_HELD = 11
EXIT_DEPENDENCY_ERROR = 12
EXIT_CIRCUIT_BREAKER = 20

FORBIDDEN_RCLONE_VERBS = frozenset({
    "sync",
    "move",
    "delete",
    "deletefile",
    "purge",
    "rmdir",
    "rmdirs",
    "mkdir",
    "dedupe",
})
RCLONE_EXIT_DIR_NOT_FOUND = 3

_DURATION_RE = re.compile(r"^(?P<num>\d+)(?P<unit>[smhd])$")
_BWLIMIT_RE = re.compile(r"^(?P<num>\d+(?:\.\d+)?)(?P<unit>[KMGkmg]?)$")
_TARGET_NAME_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_EXT_RE = re.compile(r"^[a-z0-9]{1,16}$")

_DURATION_MULTIPLIERS = {
    "s": 1,
    "m": 60,
    "h": 3600,
    "d": 86400,
}


def normalize_rel_path(raw: str) -> str:
    """Normalize a relative path and reject traversal segments."""
    if not isinstance(raw, str):
        raise ValueError("Path must be a string")
    cleaned = raw.replace("\\", "/").strip().strip("/")
    cleaned = re.sub(r"/+", "/", cleaned)
    if not cleaned:
        return ""
    segments = cleaned.split("/")
    for seg in segments:
        if seg in (".", ".."):
            raise ValueError(f"Path traversal segment '{seg}' is not allowed")
    return "/".join(segments)


def validate_duration(raw: str, allow_zero: bool) -> str | None:
    """Validate an rclone duration string (e.g. '24h', '90s')."""
    if not isinstance(raw, str):
        raise ValueError("Duration must be a string")
    cleaned = raw.strip().lower()
    match = _DURATION_RE.match(cleaned)
    if not match:
        raise ValueError(f"Invalid duration '{raw}'; expected <int>[s|m|h|d]")
    num = int(match.group("num"))
    unit = match.group("unit")
    if num == 0:
        if allow_zero:
            return None
        raise ValueError("Duration must be > 0")
    return f"{num}{unit}"


def duration_to_seconds(duration: str | None) -> int:
    """Convert a validated duration string to integer seconds."""
    if duration is None:
        return 0
    match = _DURATION_RE.match(duration.strip().lower())
    if not match:
        raise ValueError(f"Invalid duration '{duration}'")
    return int(match.group("num")) * _DURATION_MULTIPLIERS[match.group("unit")]


def validate_bwlimit(raw: str) -> str:
    """Validate a positive rclone bandwidth limit in Bytes/sec."""
    if not isinstance(raw, str):
        raise ValueError("bwlimit must be a string")
    cleaned = raw.strip()
    match = _BWLIMIT_RE.match(cleaned)
    if not match:
        raise ValueError(f"Invalid bwlimit '{raw}'; expected positive <num>[K|M|G]")
    if float(match.group("num")) <= 0:
        raise ValueError("bwlimit must be positive")
    return cleaned.upper()


class GlobalConfig(BaseModel):
    """Global daemon settings loaded from environment."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    timezone: str = "Asia/Kolkata"
    max_age: str = Field(default=None, validate_default=True)  # type: ignore[assignment]
    max_concurrent_targets: int = Field(default=2, ge=1, le=16)
    max_concurrent_per_ip: int = Field(default=1, ge=1, le=16)
    tick_interval_sec: float = Field(default=1.0, ge=0.1, le=10.0)
    lock_file: str = "./logs/.sync.lock"
    log_dir: str = "./logs"
    log_retention_days: int = Field(default=30, ge=1, le=365)
    idle_alert_hours: int = Field(default=24, ge=1, le=720)
    rclone_binary: str = "rclone"
    ec2_metadata_disabled: bool = True
    post_process_script: str | None = None
    post_process_timeout_sec: int = Field(default=300, ge=10, le=3600)

    @field_validator("timezone")
    @classmethod
    def _validate_timezone(cls, v: str) -> str:
        cleaned = v.strip()
        if not cleaned:
            raise ValueError("timezone must not be empty")
        try:
            ZoneInfo(cleaned)
        except Exception as exc:
            raise ValueError(f"Invalid IANA timezone '{v}': {exc}") from exc
        return cleaned

    @field_validator("max_age", mode="before")
    @classmethod
    def _validate_max_age(cls, v: Any) -> str:
        if v is None:
            candidate = os.environ.get("SYNC_MAX_AGE", "").strip() or "24h"
        elif isinstance(v, str):
            candidate = v.strip() or os.environ.get("SYNC_MAX_AGE", "").strip() or "24h"
        else:
            raise ValueError("SYNC_MAX_AGE must be a duration string or null")
        validated = validate_duration(candidate, allow_zero=False)
        assert validated is not None
        return validated

    @field_validator("lock_file", "log_dir", "rclone_binary")
    @classmethod
    def _validate_non_empty_str(cls, v: str) -> str:
        cleaned = v.strip()
        if not cleaned:
            raise ValueError("Value must be a non-empty string")
        return cleaned

    @field_validator("post_process_script", mode="before")
    @classmethod
    def _validate_post_process_script(cls, v: Any) -> str | None:
        if v is None:
            return None
        if not isinstance(v, str):
            raise ValueError("POST_PROCESS_SCRIPT must be a string or null")
        cleaned = v.strip()
        return cleaned or None

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> GlobalConfig:
        """Build and validate GlobalConfig from environment variables with defaults."""
        source = os.environ if env is None else env
        env_map = {
            "TIMEZONE": "timezone",
            "SYNC_MAX_AGE": "max_age",
            "MAX_CONCURRENT_TARGETS": "max_concurrent_targets",
            "MAX_CONCURRENT_PER_IP": "max_concurrent_per_ip",
            "TICK_INTERVAL_SEC": "tick_interval_sec",
            "LOCK_FILE": "lock_file",
            "LOG_DIR": "log_dir",
            "LOG_RETENTION_DAYS": "log_retention_days",
            "IDLE_ALERT_HOURS": "idle_alert_hours",
            "RCLONE_BINARY": "rclone_binary",
            "EC2_METADATA_DISABLED": "ec2_metadata_disabled",
            "POST_PROCESS_SCRIPT": "post_process_script",
            "POST_PROCESS_TIMEOUT_SEC": "post_process_timeout_sec",
        }
        kwargs: dict[str, Any] = {}
        for env_key, field_name in env_map.items():
            raw = source.get(env_key)
            if raw is not None and raw.strip():
                kwargs[field_name] = raw.strip()
        return cls(**kwargs)


class S3Config(BaseModel):
    """Amazon S3 (or S3-compatible) destination settings loaded from environment."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    bucket: str
    prefix: str
    region: str = "ap-south-1"
    provider: str = "AWS"
    endpoint: str | None = None
    dest_bucket: str | None = None
    dest_prefix: str | None = None

    @staticmethod
    def _check_bucket_name(raw: str, env_name: str) -> str:
        cleaned = raw.strip()
        if not cleaned or "/" in cleaned or "\\" in cleaned or any(c.isspace() for c in cleaned):
            raise ValueError(f"{env_name} must be non-empty without '/', '\\', or whitespace")
        return cleaned

    @field_validator("bucket")
    @classmethod
    def _validate_bucket(cls, v: str) -> str:
        return cls._check_bucket_name(v, "S3_BUCKET")

    @field_validator("dest_bucket", mode="before")
    @classmethod
    def _validate_dest_bucket(cls, v: Any) -> str | None:
        if v is None:
            return None
        if not isinstance(v, str):
            raise ValueError("S3_DEST_BUCKET must be a string or null")
        cleaned = v.strip()
        if not cleaned:
            return None
        return cls._check_bucket_name(cleaned, "S3_DEST_BUCKET")

    @field_validator("prefix", mode="before")
    @classmethod
    def _validate_prefix(cls, v: Any) -> str:
        if v is None:
            raise ValueError("Missing required environment variable 'S3_PREFIX'")
        norm = normalize_rel_path(v)
        if not norm:
            raise ValueError("S3_PREFIX must not be empty")
        return norm

    @field_validator("dest_prefix", mode="before")
    @classmethod
    def _validate_dest_prefix(cls, v: Any) -> str | None:
        if v is None:
            return None
        norm = normalize_rel_path(v)
        if not norm:
            raise ValueError("S3_DEST_PREFIX must not be empty when set")
        return norm

    @field_validator("region", "provider")
    @classmethod
    def _validate_non_empty(cls, v: str) -> str:
        cleaned = v.strip()
        if not cleaned:
            raise ValueError("Value must be non-empty")
        return cleaned

    @field_validator("endpoint", mode="before")
    @classmethod
    def _validate_endpoint(cls, v: Any) -> str | None:
        if v is None:
            return None
        if not isinstance(v, str):
            raise ValueError("S3_ENDPOINT must be a string or null")
        cleaned = v.strip()
        return cleaned or None

    @model_validator(mode="after")
    def _validate_destination(self) -> S3Config:
        if self.dest_bucket is not None and self.dest_prefix is None:
            raise ValueError("S3_DEST_BUCKET requires S3_DEST_PREFIX")
        if self.dest_prefix is not None and self.effective_dest_bucket == self.bucket:
            if (
                self.prefix == self.dest_prefix
                or self.prefix.startswith(f"{self.dest_prefix}/")
                or self.dest_prefix.startswith(f"{self.prefix}/")
            ):
                raise ValueError(
                    "S3_PREFIX and S3_DEST_PREFIX must not overlap in the same bucket"
                )
        return self

    @property
    def effective_dest_bucket(self) -> str:
        """Return target bucket for post-processed logs, defaulting to S3_BUCKET."""
        return self.dest_bucket or self.bucket

    @property
    def s3_destination_uri(self) -> str | None:
        """Return s3://<bucket>/<dest_prefix> when post-processing destination is configured."""
        if self.dest_prefix is None:
            return None
        return f"s3://{self.effective_dest_bucket}/{self.dest_prefix}"

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> S3Config:
        """Build and validate S3Config strictly from environment variables."""
        source = os.environ if env is None else env
        bucket = source.get("S3_BUCKET", "").strip()
        if not bucket:
            raise ValueError("Missing required environment variable 'S3_BUCKET'")
        if "S3_PREFIX" not in source or not source.get("S3_PREFIX", "").strip():
            raise ValueError("Missing required environment variable 'S3_PREFIX'")
        region = (
            source.get("S3_REGION")
            or source.get("AWS_REGION")
            or source.get("AWS_DEFAULT_REGION")
            or "ap-south-1"
        ).strip()
        provider = (source.get("S3_PROVIDER") or "AWS").strip() or "AWS"
        endpoint = (source.get("S3_ENDPOINT") or "").strip() or None

        dest_bucket: str | None = (source.get("S3_DEST_BUCKET") or "").strip() or None
        dest_prefix: str | None = (source.get("S3_DEST_PREFIX") or "").strip() or None
        dest_uri = (source.get("S3_DESTINATION_URI") or "").strip()
        if dest_prefix is None and dest_uri:
            if not dest_uri.startswith("s3://") or "/" not in dest_uri[5:]:
                raise ValueError(
                    "S3_DESTINATION_URI must be formatted as s3://<bucket>/<non-empty-prefix>"
                )
            uri_bucket, uri_prefix = dest_uri[5:].split("/", 1)
            dest_bucket = dest_bucket or uri_bucket
            dest_prefix = uri_prefix

        return cls(
            bucket=bucket,
            prefix=source["S3_PREFIX"],
            region=region,
            provider=provider,
            endpoint=endpoint,
            dest_bucket=dest_bucket,
            dest_prefix=dest_prefix,
        )


class TargetConfig(BaseModel):
    """Per-machine SMB share sync configuration."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    name: str
    enabled: bool = True
    daily_append: bool = False
    ip: str
    port: int = Field(default=445, ge=1, le=65535)
    domain: str | None = None
    username: str
    password_obscured: SecretStr
    smb_share: str
    smb_subpath: str = ""
    date_format: str | None = None
    rollover_window_min: int = Field(default=0, ge=0, le=720)
    max_depth: int | None = Field(default=None, ge=1, le=16)
    file_extensions: list[str]
    exclude_patterns: list[str] = Field(default_factory=list)
    polling_interval_sec: int = Field(..., ge=15, le=86400)
    max_age: str | None = None
    min_age: str | None = None
    bwlimit: str
    transfers: int = Field(default=2, ge=1, le=8)
    checkers: int = Field(default=4, ge=1, le=32)
    contimeout_sec: int = Field(default=15, ge=5, le=120)
    idle_timeout_sec: int = Field(default=60, ge=10, le=600)
    timeout_sec: int = Field(default=180, ge=30, le=3600)
    plan_no: str | None = None
    bay_no: str | None = None
    side: Literal["TOP", "BOT"] | None = None
    layout: Literal["files", "board_folders"] | None = None
    date_pattern: str | None = None

    @field_validator("name")
    @classmethod
    def _validate_name(cls, v: str) -> str:
        cleaned = v.strip()
        if not _TARGET_NAME_RE.match(cleaned):
            raise ValueError(
                f"target.name '{v}' must match ^[A-Za-z0-9_-]{{1,64}}$"
            )
        return cleaned

    @field_validator("ip")
    @classmethod
    def _validate_ip(cls, v: str) -> str:
        cleaned = v.strip()
        if not cleaned or "/" in cleaned or "\\" in cleaned or any(c.isspace() for c in cleaned):
            raise ValueError(f"target.ip '{v}' must be non-empty without whitespace, '/', or '\\'")
        return cleaned

    @field_validator("domain", mode="before")
    @classmethod
    def _normalize_domain(cls, v: Any) -> str | None:
        if v is None:
            return None
        if not isinstance(v, str):
            raise ValueError("target.domain must be a string or null")
        cleaned = v.strip()
        return cleaned or None

    @field_validator("username")
    @classmethod
    def _validate_username(cls, v: str) -> str:
        cleaned = v.strip()
        if not cleaned:
            raise ValueError("target.username must not be empty")
        return cleaned

    @field_validator("password_obscured", mode="before")
    @classmethod
    def _validate_password_obscured(cls, v: Any) -> Any:
        if isinstance(v, SecretStr):
            if not v.get_secret_value().strip():
                raise ValueError("password_obscured must not be empty")
            return v
        if isinstance(v, str):
            if not v.strip():
                raise ValueError("password_obscured must not be empty")
            return v
        raise ValueError("password_obscured must be a non-empty string")

    @field_validator("smb_share")
    @classmethod
    def _validate_smb_share(cls, v: str) -> str:
        cleaned = v.strip()
        if (
            not cleaned
            or "/" in cleaned
            or "\\" in cleaned
            or cleaned in (".", "..")
        ):
            raise ValueError(f"smb_share '{v}' must be a single valid share segment")
        return cleaned

    @field_validator("smb_subpath", mode="before")
    @classmethod
    def _validate_smb_subpath(cls, v: Any) -> str:
        if v is None:
            return ""
        return normalize_rel_path(v)

    @field_validator("date_format", mode="before")
    @classmethod
    def _validate_date_format(cls, v: Any) -> str | None:
        if v is None:
            return None
        if not isinstance(v, str):
            raise ValueError("date_format must be a string or null")
        norm = normalize_rel_path(v)
        if not norm:
            raise ValueError("date_format must not be empty if provided")
        try:
            datetime.now().strftime(norm)
        except Exception as exc:
            raise ValueError(f"Invalid date_format '{v}': {exc}") from exc
        return norm

    @field_validator("file_extensions")
    @classmethod
    def _validate_extensions(cls, v: list[str]) -> list[str]:
        if not v:
            raise ValueError("file_extensions must be a non-empty list")
        result: list[str] = []
        seen: set[str] = set()
        for raw in v:
            if not isinstance(raw, str):
                raise ValueError("Each file extension must be a string")
            ext = raw.strip().lstrip(".").lower()
            if not _EXT_RE.match(ext):
                raise ValueError(
                    f"Invalid file extension '{raw}'; expected ^[a-z0-9]{{1,16}}$"
                )
            if ext not in seen:
                seen.add(ext)
                result.append(ext)
        return result

    @field_validator("exclude_patterns")
    @classmethod
    def _validate_excludes(cls, v: list[str]) -> list[str]:
        normalized: list[str] = []
        for raw in v:
            if not isinstance(raw, str):
                raise ValueError("Each exclude_pattern must be a string")
            pat = re.sub(r"/+", "/", raw.strip().replace("\\", "/"))
            if not pat:
                raise ValueError("exclude_patterns entries must not be empty")
            if pat.startswith(("+", "-")):
                raise ValueError(
                    f"exclude_pattern '{raw}' must not start with '+' or '-'"
                )
            if ".." in pat.split("/"):
                raise ValueError(
                    f"exclude_pattern '{raw}' must not contain '..' segments"
                )
            if not any(ch in pat for ch in ("*", "?", ".", "/")):
                raise ValueError(
                    f"Directory exclude pattern '{raw}' must end with '/' or '/**' (e.g. '{pat}/')"
                )
            normalized.append(pat)
        return normalized

    @field_validator("max_age", mode="before")
    @classmethod
    def _validate_target_max_age(cls, v: Any) -> str | None:
        if v is None:
            return None
        return validate_duration(v, allow_zero=False)

    @field_validator("min_age", mode="before")
    @classmethod
    def _validate_target_min_age(cls, v: Any) -> str | None:
        if v is None:
            return None
        return validate_duration(v, allow_zero=True)

    @field_validator("bwlimit", mode="before")
    @classmethod
    def _validate_target_bwlimit(cls, v: Any) -> str:
        return validate_bwlimit(v)

    @field_validator("plan_no", "bay_no", mode="before")
    @classmethod
    def _validate_optional_component(cls, v: Any) -> str | None:
        if v is None:
            return None
        if not isinstance(v, str):
            raise ValueError("Component must be a string or null")
        cleaned = v.strip()
        if not cleaned:
            return None
        if "/" in cleaned or "\\" in cleaned or cleaned in (".", "..") or any(ord(c) < 32 for c in cleaned):
            raise ValueError(f"Invalid path component '{v}'")
        return cleaned

    @field_validator("date_pattern", mode="before")
    @classmethod
    def _validate_date_pattern(cls, v: Any) -> str | None:
        if v is None:
            return None
        if not isinstance(v, str):
            raise ValueError("date_pattern must be a string or null")
        cleaned = v.strip()
        if not cleaned:
            return None
        if "(?P<date>" not in cleaned:
            raise ValueError("date_pattern must contain a named '(?P<date>...)' group")
        re.compile(cleaned)
        return cleaned

    @model_validator(mode="after")
    def _validate_cross_fields(self) -> TargetConfig:
        if self.daily_append and self.min_age is not None:
            raise ValueError("daily_append targets must set min_age: null")

        if self.date_format is not None and self.rollover_window_min > 0:
            min_required_sec = (
                self.polling_interval_sec
                + duration_to_seconds(self.min_age)
                + self.timeout_sec
            )
            if self.rollover_window_min * 60 < min_required_sec:
                min_safe_min = (min_required_sec + 59) // 60
                raise ValueError(
                    f"Target '{self.name}' rollover_window_min={self.rollover_window_min} "
                    f"({self.rollover_window_min * 60}s) is smaller than polling+min_age+timeout "
                    f"({min_required_sec}s); minimum safe rollover_window_min is {min_safe_min}"
                )

        if self.timeout_sec <= self.contimeout_sec:
            raise ValueError(
                f"Target '{self.name}' timeout_sec ({self.timeout_sec}) must be > contimeout_sec ({self.contimeout_sec})"
            )
        return self

    @property
    def smb_full_path(self) -> str:
        """Return '<smb_share>/<smb_subpath>' or '<smb_share>' when subpath is empty."""
        return f"{self.smb_share}/{self.smb_subpath}" if self.smb_subpath else self.smb_share

    @property
    def credential_key(self) -> tuple[str | None, str, str | None]:
        """Return credential identity tuple scoped by AD domain or local machine IP."""
        if self.domain:
            return (self.domain.upper(), self.username.lower(), None)
        return (None, self.username.lower(), self.ip)

    def resolve_password_obscured(
        self, env: Mapping[str, str] | None = None
    ) -> SecretStr:
        """Return the obscured SMB password configured directly on this target."""
        return self.password_obscured

    def effective_max_age(
        self, global_cfg: GlobalConfig, override: str | None = None
    ) -> str:
        """Return effective max_age with CLI override > target > global precedence."""
        return override or self.max_age or global_cfg.max_age

    def build_s3_dest_path(
        self, s3_cfg: S3Config, resolved_subpath: str | None = None
    ) -> str:
        """Build the machine-scoped S3 destination path '<bucket>/<prefix>/<target.name>/...'."""
        parts = [s3_cfg.prefix, self.name, self.smb_full_path, resolved_subpath]
        joined = "/".join(p for p in parts if p)
        return f"{s3_cfg.bucket}/{joined}"

    @property
    def effective_layout(self) -> Literal["files", "board_folders"]:
        """Return explicit layout or infer from max_depth (1 => files, else board_folders)."""
        if self.layout is not None:
            return self.layout
        return "files" if self.max_depth == 1 else "board_folders"

    def build_final_dest_root(self, s3_cfg: S3Config) -> str | None:
        """Build the post-processed S3 root '<dest_prefix>[/<plan_no>][/<bay_no>][/<side>]/<target.name>'."""
        if s3_cfg.dest_prefix is None:
            return None
        parts = [s3_cfg.dest_prefix, self.plan_no, self.bay_no, self.side, self.name]
        return "/".join(p for p in parts if p)


class AppConfig(BaseModel):
    """Root application configuration."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    global_: GlobalConfig = Field(default=None, validate_default=True, alias="global")  # type: ignore[assignment]
    s3: S3Config = Field(default=None, validate_default=True)  # type: ignore[assignment]
    targets: list[TargetConfig]

    @field_validator("global_", mode="before")
    @classmethod
    def _load_global_from_env(cls, v: Any) -> Any:
        if v is None:
            return GlobalConfig.from_env(os.environ)
        return v

    @field_validator("s3", mode="before")
    @classmethod
    def _load_s3_from_env(cls, v: Any) -> Any:
        if v is None:
            return S3Config.from_env(os.environ)
        return v

    @model_validator(mode="before")
    @classmethod
    def _reject_yaml_env_sections(cls, data: Any) -> Any:
        if isinstance(data, dict):
            for forbidden in ("global", "s3"):
                if forbidden in data:
                    raise ValueError(
                        f"Top-level '{forbidden}' section is not allowed in YAML config; "
                        f"configure {forbidden} settings in environment/.env"
                    )
        return data

    @model_validator(mode="after")
    def _validate_app(self) -> AppConfig:
        if len(self.targets) < 1:
            raise ValueError("Configuration must define at least one target")

        seen_names: set[str] = set()
        for target in self.targets:
            if target.name in seen_names:
                raise ValueError(f"Duplicate target name '{target.name}'")
            seen_names.add(target.name)

        if not any(t.enabled for t in self.targets):
            raise ValueError("At least one target must be enabled")

        collisions = find_destination_collisions(self)
        if collisions:
            raise ValueError("; ".join(collisions))
        return self


def find_destination_collisions(cfg: AppConfig) -> list[str]:
    """Detect exact or prefix-overlapping S3 destination paths among enabled targets."""
    enabled = [t for t in cfg.targets if t.enabled]
    paths = [(t.name, t.build_s3_dest_path(cfg.s3)) for t in enabled]
    errors: list[str] = []
    for i in range(len(paths)):
        name_a, path_a = paths[i]
        for j in range(i + 1, len(paths)):
            name_b, path_b = paths[j]
            if (
                path_a == path_b
                or path_a.startswith(f"{path_b}/")
                or path_b.startswith(f"{path_a}/")
            ):
                errors.append(
                    f"S3 destination collision between '{name_a}' ({path_a}) and '{name_b}' ({path_b})"
                )
    return errors


def load_config(path: Path) -> AppConfig:
    """Load and validate configuration from a YAML file."""
    if not path.is_file():
        raise FileNotFoundError(f"Config file not found: {path}")
    raw_text = path.read_text(encoding="utf-8")
    data = yaml.safe_load(raw_text)
    if not isinstance(data, dict):
        raise ValueError(f"Config file '{path}' must contain a YAML mapping")
    return AppConfig.model_validate(data)
