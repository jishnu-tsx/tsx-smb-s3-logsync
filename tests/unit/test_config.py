"""Unit tests for log_sync.config."""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from log_sync.config import (
    AppConfig,
    S3Config,
    TargetConfig,
    find_destination_collisions,
    load_config,
)
from tests.conftest import make_app_config, make_global_dict, make_s3_dict, make_target_dict


def test_load_example_yaml(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Valid YAML loads global/targets and reads S3 settings from environment."""
    monkeypatch.delenv("SYNC_MAX_AGE", raising=False)
    monkeypatch.setenv("S3_BUCKET", "plant-raw-logs")
    monkeypatch.setenv("S3_PREFIX", "/production/line1/")
    monkeypatch.setenv("S3_REGION", "ap-south-1")

    yaml_path = tmp_path / "targets.yaml"
    yaml_path.write_text(
        """
targets:
  - name: "spi_line1_01"
    daily_append: false
    ip: "10.10.1.11"
    port: 445
    domain: "FACTORY"
    username: "svc_logsync"
    password_obscured: "OBSCURED_PW"
    smb_share: "LogsShare"
    smb_subpath: "reports/output"
    max_depth: 1
    file_extensions: ["xml", "csv"]
    polling_interval_sec: 300
    min_age: "90s"
    bwlimit: "4M"
  - name: "pnp_line1_02"
    daily_append: true
    ip: "10.10.1.12"
    domain: null
    username: "local_logsync"
    password_obscured: "OBSCURED_PW_2"
    smb_share: "DailyLogs"
    smb_subpath: "output"
    date_format: "%Y-%m-%d"
    rollover_window_min: 60
    max_depth: 1
    file_extensions: ["txt", "log"]
    polling_interval_sec: 300
    min_age: null
    bwlimit: "4M"
  - name: "aoi_line1_03"
    daily_append: false
    ip: "10.10.1.13"
    domain: "FACTORY"
    username: "svc_logsync"
    password_obscured: "OBSCURED_PW"
    smb_share: "ArchiveShare"
    smb_subpath: "data"
    date_format: "%y/%m"
    rollover_window_min: 90
    max_depth: 2
    file_extensions: ["jpg", "pgm"]
    exclude_patterns: ["temp/", "backup/"]
    polling_interval_sec: 300
    min_age: "10s"
    bwlimit: "4M"
""",
        encoding="utf-8",
    )
    cfg = load_config(yaml_path)

    assert cfg.global_.timezone == "Asia/Kolkata"
    assert cfg.global_.max_age == "24h"
    assert cfg.global_.idle_alert_hours == 24
    assert cfg.s3.bucket == "plant-raw-logs"
    assert cfg.s3.prefix == "production/line1"
    assert cfg.s3.region == "ap-south-1"
    assert cfg.s3.provider == "AWS"
    assert len(cfg.targets) == 3

    t0, t1, t2 = cfg.targets
    assert t0.daily_append is False
    assert t0.port == 445
    assert t0.max_depth == 1
    assert t0.bwlimit == "4M"

    assert t1.daily_append is True
    assert t1.min_age is None
    assert t1.date_format == "%Y-%m-%d"
    assert t1.domain is None

    assert t2.date_format == "%y/%m"
    assert t2.max_depth == 2
    assert t2.exclude_patterns == ["temp/", "backup/"]


def test_env_fallbacks_and_max_age_precedence(monkeypatch: pytest.MonkeyPatch) -> None:
    """Global & S3 env vars work with defaults; S3_BUCKET/S3_PREFIX required; YAML global/s3 rejected."""
    monkeypatch.setenv("SYNC_MAX_AGE", "12h")
    monkeypatch.setenv("MAX_CONCURRENT_PER_IP", "3")
    monkeypatch.setenv("MAX_CONCURRENT_TARGETS", "4")
    monkeypatch.setenv("S3_BUCKET", "plant-raw-logs")
    monkeypatch.setenv("S3_PREFIX", "/plant/line9/")

    cfg = AppConfig.model_validate(
        {
            "targets": [
                make_target_dict(name="t_inherit", max_age=None),
                make_target_dict(name="t_custom", max_age="6h"),
            ],
        }
    )
    assert cfg.global_.max_age == "12h"
    assert cfg.global_.max_concurrent_per_ip == 3
    assert cfg.global_.max_concurrent_targets == 4
    assert cfg.s3.bucket == "plant-raw-logs"
    assert cfg.s3.prefix == "plant/line9"
    assert cfg.targets[0].effective_max_age(cfg.global_) == "12h"
    assert cfg.targets[1].effective_max_age(cfg.global_) == "6h"
    assert cfg.targets[1].effective_max_age(cfg.global_, override="72h") == "72h"

    monkeypatch.delenv("SYNC_MAX_AGE", raising=False)
    monkeypatch.delenv("MAX_CONCURRENT_PER_IP", raising=False)
    cfg_default = AppConfig.model_validate(
        {
            "targets": [make_target_dict()],
        }
    )
    assert cfg_default.global_.max_age == "24h"
    assert cfg_default.global_.max_concurrent_per_ip == 1
    assert cfg_default.global_.lock_file == "./logs/.sync.lock"
    assert cfg_default.global_.log_dir == "./logs"

    # Invalid MAX_CONCURRENT_PER_IP must fail
    monkeypatch.setenv("MAX_CONCURRENT_PER_IP", "0")
    with pytest.raises(ValidationError):
        AppConfig.model_validate({"targets": [make_target_dict()]})
    monkeypatch.delenv("MAX_CONCURRENT_PER_IP", raising=False)

    # Missing S3_BUCKET or S3_PREFIX must fail
    monkeypatch.delenv("S3_BUCKET", raising=False)
    with pytest.raises(ValidationError, match="S3_BUCKET"):
        AppConfig.model_validate({"targets": [make_target_dict()]})

    monkeypatch.setenv("S3_BUCKET", "plant-raw-logs")
    monkeypatch.delenv("S3_PREFIX", raising=False)
    with pytest.raises(ValidationError, match="S3_PREFIX"):
        AppConfig.model_validate({"targets": [make_target_dict()]})

    # Top-level s3 or global section in YAML must be rejected
    monkeypatch.setenv("S3_PREFIX", "plant/line9")
    with pytest.raises(ValidationError, match="not allowed in YAML"):
        AppConfig.model_validate(
            {
                "s3": make_s3_dict(),
                "targets": [make_target_dict()],
            }
        )
    with pytest.raises(ValidationError, match="not allowed in YAML"):
        AppConfig.model_validate(
            {
                "global": make_global_dict(),
                "targets": [make_target_dict()],
            }
        )


def test_build_s3_dest_path_machine_scoped() -> None:
    """Identical shares/subpaths on different machines produce distinct S3 prefixes."""
    s3 = S3Config.model_validate(make_s3_dict(prefix="prod/line1"))
    t1 = TargetConfig.model_validate(
        make_target_dict(name="aoi_01", smb_share="LogsShare", smb_subpath="reports/output")
    )
    t2 = TargetConfig.model_validate(
        make_target_dict(name="aoi_02", smb_share="LogsShare", smb_subpath="reports/output")
    )
    p1 = t1.build_s3_dest_path(s3)
    p2 = t2.build_s3_dest_path(s3)
    assert p1 == "plant-raw-logs/prod/line1/aoi_01/LogsShare/reports/output"
    assert p2 == "plant-raw-logs/prod/line1/aoi_02/LogsShare/reports/output"
    assert p1 != p2
    assert t1.build_s3_dest_path(s3, "2026-12-16") == (
        "plant-raw-logs/prod/line1/aoi_01/LogsShare/reports/output/2026-12-16"
    )


@pytest.mark.parametrize(
    "bad_subpath",
    ["../escape", "a/../b", "./local", "a/./b", "..", "."],
)
def test_rejects_traversal_in_paths(bad_subpath: str) -> None:
    """Rejects . and .. segments in smb_subpath, s3.prefix, and date_format."""
    with pytest.raises(ValidationError):
        TargetConfig.model_validate(make_target_dict(smb_subpath=bad_subpath))
    with pytest.raises(ValidationError):
        S3Config.model_validate(make_s3_dict(prefix=bad_subpath))
    with pytest.raises(ValidationError):
        TargetConfig.model_validate(make_target_dict(date_format=bad_subpath))


def test_normalizes_backslashes_and_domain_whitespace() -> None:
    """Normalizes Windows backslashes and converts blank domain to None."""
    s3 = S3Config.model_validate(make_s3_dict(prefix=r"\a\b\c\\"))
    assert s3.prefix == "a/b/c"

    target = TargetConfig.model_validate(
        make_target_dict(smb_subpath=r"\x\y\z\\", domain="   ")
    )
    assert target.smb_subpath == "x/y/z"
    assert target.domain is None


def test_daily_append_and_rollover_constraints() -> None:
    """Rejects daily_append+min_age and undersized rollover_window_min."""
    with pytest.raises(ValidationError, match="daily_append"):
        TargetConfig.model_validate(make_target_dict(daily_append=True, min_age="60s"))

    # polling(300) + min_age(90) + timeout(180) = 570s -> rollover 9 min (540s) fails
    with pytest.raises(ValidationError, match="rollover_window_min"):
        TargetConfig.model_validate(
            make_target_dict(
                date_format="%Y-%m-%d",
                rollover_window_min=9,
                polling_interval_sec=300,
                min_age="90s",
                timeout_sec=180,
            )
        )

    # rollover 10 min (600s >= 570s) succeeds
    ok = TargetConfig.model_validate(
        make_target_dict(
            date_format="%Y-%m-%d",
            rollover_window_min=10,
            polling_interval_sec=300,
            min_age="90s",
            timeout_sec=180,
        )
    )
    assert ok.rollover_window_min == 10


@pytest.mark.parametrize("bad_bw", ["0", "0M", "-5M", "off", "", "10X"])
def test_rejects_invalid_bwlimit(bad_bw: str) -> None:
    """Rejects zero, negative, or malformed bwlimit values."""
    with pytest.raises(ValidationError):
        TargetConfig.model_validate(make_target_dict(bwlimit=bad_bw))


@pytest.mark.parametrize("bad_dur", ["0h", "0s", "-1h", "abc", "10w", ""])
def test_rejects_invalid_max_age(bad_dur: str) -> None:
    """Rejects zero or malformed max_age durations."""
    with pytest.raises(ValidationError):
        TargetConfig.model_validate(make_target_dict(max_age=bad_dur))


def test_rejects_bad_excludes_and_extensions_and_normalizes() -> None:
    """Rejects bare exclude names and invalid extensions; normalizes valid inputs."""
    with pytest.raises(ValidationError, match="Directory exclude pattern"):
        TargetConfig.model_validate(make_target_dict(exclude_patterns=["temp"]))

    with pytest.raises(ValidationError):
        TargetConfig.model_validate(make_target_dict(exclude_patterns=["- *.tmp"]))

    with pytest.raises(ValidationError):
        TargetConfig.model_validate(make_target_dict(file_extensions=[]))

    with pytest.raises(ValidationError):
        TargetConfig.model_validate(make_target_dict(file_extensions=["*"]))

    t = TargetConfig.model_validate(
        make_target_dict(
            min_age="0s",
            file_extensions=[".CSV", " xml ", "csv"],
            exclude_patterns=[r"temp\\", "old/**"],
            bwlimit="8m",
        )
    )
    assert t.min_age is None
    assert t.file_extensions == ["csv", "xml"]
    assert t.exclude_patterns == ["temp/", "old/**"]
    assert t.bwlimit == "8M"


def test_password_obscured_required_and_masked() -> None:
    """Requires non-empty password_obscured, rejects password_env/null, and masks SecretStr."""
    with pytest.raises(ValidationError):
        TargetConfig.model_validate(make_target_dict(password_obscured=None))

    with pytest.raises(ValidationError):
        TargetConfig.model_validate(make_target_dict(password_obscured="   "))

    with pytest.raises(ValidationError):
        TargetConfig.model_validate(make_target_dict(password_env="SMB_PW"))

    t_inline = TargetConfig.model_validate(make_target_dict(password_obscured="TOP_SECRET_OBS"))
    assert "TOP_SECRET_OBS" not in repr(t_inline)
    assert "TOP_SECRET_OBS" not in str(t_inline)
    assert t_inline.resolve_password_obscured().get_secret_value() == "TOP_SECRET_OBS"


def test_rejects_duplicates_unknown_keys_disabled_only_and_collisions() -> None:
    """Rejects duplicate names, extra keys, all-disabled targets, and destination collisions."""
    with pytest.raises(ValidationError, match="Duplicate target name"):
        make_app_config(
            targets=[
                make_target_dict(name="dup"),
                make_target_dict(name="dup", ip="10.10.1.12"),
            ]
        )

    with pytest.raises(ValidationError):
        AppConfig.model_validate({"unknown_key": 123, "targets": [make_target_dict()]})

    with pytest.raises(ValidationError, match="At least one target must be enabled"):
        make_app_config(targets=[make_target_dict(enabled=False)])

    # Direct collision detection test using model_construct to verify find_destination_collisions
    t1 = TargetConfig.model_validate(
        make_target_dict(name="same_name", smb_share="Logs", smb_subpath="a")
    )
    t2 = TargetConfig.model_validate(
        make_target_dict(name="same_name", smb_share="Logs", smb_subpath="a/b")
    )
    constructed = AppConfig.model_construct(
        global_=make_app_config().global_,
        s3=make_app_config().s3,
        targets=[t1, t2],
    )
    collisions = find_destination_collisions(constructed)
    assert len(collisions) == 1
    assert "S3 destination collision" in collisions[0]


def test_s3_dest_prefix_option_a_and_target_final_path(monkeypatch: pytest.MonkeyPatch) -> None:
    """S3_DEST_PREFIX normalizes multi-segment paths, forbids overlap, and resolves machine roots."""
    monkeypatch.setenv("S3_BUCKET", "plant-raw-logs")
    monkeypatch.setenv("S3_PREFIX", "/temp/jabil/")
    monkeypatch.setenv("S3_DEST_PREFIX", "/production/plant1/lineA/")

    s3 = S3Config.from_env()
    assert s3.prefix == "temp/jabil"
    assert s3.dest_prefix == "production/plant1/lineA"
    assert s3.effective_dest_bucket == "plant-raw-logs"
    assert s3.s3_destination_uri == "s3://plant-raw-logs/production/plant1/lineA"

    t_existing = TargetConfig.model_validate(make_target_dict(name="aoi", max_depth=2))
    assert t_existing.effective_layout == "board_folders"
    assert t_existing.build_final_dest_root(s3) == "production/plant1/lineA/aoi"

    t_hier = TargetConfig.model_validate(
        make_target_dict(
            name="gpx",
            max_depth=1,
            plan_no="P01",
            bay_no="B02",
            side="TOP",
        )
    )
    assert t_hier.effective_layout == "files"
    assert t_hier.build_final_dest_root(s3) == "production/plant1/lineA/P01/B02/TOP/gpx"

    # Overlapping S3_PREFIX and S3_DEST_PREFIX in same bucket must fail
    monkeypatch.setenv("S3_DEST_PREFIX", "temp/jabil/final")
    with pytest.raises(ValidationError, match="must not overlap"):
        S3Config.from_env()

    # Same prefix in a separate S3_DEST_BUCKET is allowed
    monkeypatch.setenv("S3_DEST_BUCKET", "plant-archive-logs")
    s3_cross = S3Config.from_env()
    assert s3_cross.s3_destination_uri == "s3://plant-archive-logs/temp/jabil/final"
    monkeypatch.delenv("S3_DEST_BUCKET", raising=False)

    # S3_DEST_BUCKET without S3_DEST_PREFIX must fail
    monkeypatch.delenv("S3_DEST_PREFIX", raising=False)
    monkeypatch.setenv("S3_DEST_BUCKET", "plant-archive-logs")
    with pytest.raises(ValidationError, match="S3_DEST_BUCKET requires S3_DEST_PREFIX"):
        S3Config.from_env()
