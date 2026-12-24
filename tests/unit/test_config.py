"""Unit tests for log_sync.config."""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from log_sync.config import (
    STRFTIME_DIRECTIVE_RE,
    AppConfig,
    S3Config,
    TargetConfig,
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
    plant_name: "plant1"
    bay_name: "bay1"
    side: "TOP"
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
    bwlimit: 32
  - name: "pnp_line1_02"
    plant_name: "plant1"
    bay_name: "bay1"
    side: "TOP"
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
    bwlimit: 32
  - name: "aoi_line1_03"
    plant_name: "plant1"
    bay_name: "bay2"
    side: "BOT"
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
    bwlimit: 32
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
    """Builds <bucket>/<prefix>/<plant_name>/<bay_name>/<side>/<target.name>/<smb_share>/... without machine IP."""
    s3 = S3Config.model_validate(make_s3_dict(prefix="prod/line1"))
    t1 = TargetConfig.model_validate(
        make_target_dict(
            name="aoi_01",
            plant_name="plantA",
            bay_name="bay2",
            side="TOP",
            ip="10.10.1.11",
            smb_share="LogsShare",
            smb_subpath="reports/output",
        )
    )
    t2 = TargetConfig.model_validate(
        make_target_dict(
            name="aoi_01",
            plant_name="plantA",
            bay_name="bay2",
            side="BOT",
            ip="10.10.1.12",
            smb_share="LogsShare",
            smb_subpath="reports/output",
        )
    )
    p1 = t1.build_s3_dest_path(s3)
    p2 = t2.build_s3_dest_path(s3)
    assert p1 == "plant-raw-logs/prod/line1/plantA/bay2/TOP/aoi_01/LogsShare/reports/output"
    assert p2 == "plant-raw-logs/prod/line1/plantA/bay2/BOT/aoi_01/LogsShare/reports/output"
    assert p1 != p2
    assert "10.10.1.11" not in p1
    assert "10.10.1.12" not in p2
    assert t1.build_s3_dest_path(s3, "2026-12-16") == (
        "plant-raw-logs/prod/line1/plantA/bay2/TOP/aoi_01/LogsShare/reports/output/2026-12-16"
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


@pytest.mark.parametrize(
    "bad_bw",
    ["0", "0Mbps", "-5", "-5Mbps", "4M", "4K", "4G", "off", "", "10X", 0, -10, False, float("nan"), float("inf")],
)
def test_rejects_invalid_bwlimit(bad_bw: object) -> None:
    """Rejects zero, negative, non-Mbps unit suffixes, booleans, or malformed bwlimit values."""
    with pytest.raises(ValidationError):
        TargetConfig.model_validate(make_target_dict(bwlimit=bad_bw))


@pytest.mark.parametrize(
    ("raw_bw", "expected_rclone"),
    [
        (32, "4M"),
        (32.0, "4M"),
        ("32", "4M"),
        ("32Mbps", "4M"),
        ("32 mbps", "4M"),
        ("10mbit", "1.25M"),
        (10, "1.25M"),
        (8, "1M"),
        (4, "0.5M"),
        (1, "0.125M"),
        (0.5, "0.0625M"),
    ],
)
def test_bwlimit_converts_mbps_to_rclone_mbs(raw_bw: object, expected_rclone: str) -> None:
    """Converts conventional Mbps config values into rclone --bwlimit MB/s ('<val>M')."""
    t = TargetConfig.model_validate(make_target_dict(bwlimit=raw_bw))
    assert t.bwlimit == expected_rclone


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
            bwlimit="64Mbps",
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
    assert t_inline.password_obscured.get_secret_value() == "TOP_SECRET_OBS"


def test_rejects_duplicates_unknown_keys_and_disabled_only() -> None:
    """Rejects duplicate (plant_name, bay_name, side, name), extra keys, and all-disabled targets."""
    with pytest.raises(ValidationError, match="Duplicate target name"):
        make_app_config(
            targets=[
                make_target_dict(name="dup", side="TOP"),
                make_target_dict(name="dup", side="TOP", ip="10.10.1.12"),
            ]
        )

    cfg_both_sides = make_app_config(
        targets=[
            make_target_dict(name="aoi", plant_name="plant1", bay_name="bay1", side="TOP", ip="10.10.1.11"),
            make_target_dict(name="aoi", plant_name="plant1", bay_name="bay1", side="BOT", ip="10.10.1.12"),
            make_target_dict(name="aoi", plant_name="plant1", bay_name="bay2", side="TOP", ip="10.10.1.13"),
        ]
    )
    assert [t.target_key for t in cfg_both_sides.targets] == [
        ("plant1", "bay1", "TOP", "aoi"),
        ("plant1", "bay1", "BOT", "aoi"),
        ("plant1", "bay2", "TOP", "aoi"),
    ]

    with pytest.raises(ValidationError):
        AppConfig.model_validate({"unknown_key": 123, "targets": [make_target_dict()]})

    with pytest.raises(ValidationError, match="At least one target must be enabled"):
        make_app_config(targets=[make_target_dict(enabled=False)])


def test_plant_bay_and_side_mandatory_validation() -> None:
    """Enforces mandatory plant_name, bay_name, and Literal['TOP', 'BOT'] side."""
    for missing_field in ("plant_name", "bay_name", "side"):
        d = make_target_dict()
        d.pop(missing_field)
        with pytest.raises(ValidationError):
            TargetConfig.model_validate(d)

    for bad_loc in ("", "   ", "a/b", r"a\b", ".", "..", "a\nb"):
        with pytest.raises(ValidationError):
            TargetConfig.model_validate(make_target_dict(plant_name=bad_loc))
        with pytest.raises(ValidationError):
            TargetConfig.model_validate(make_target_dict(bay_name=bad_loc))

    for bad_side in ("BOTTOM", "top", "bot", "", "LEFT"):
        with pytest.raises(ValidationError):
            TargetConfig.model_validate(make_target_dict(side=bad_side))

    t_top = TargetConfig.model_validate(
        make_target_dict(plant_name=" Plant 1 ", bay_name=" Bay A ", side=" TOP ")
    )
    assert t_top.plant_name == "Plant 1"
    assert t_top.bay_name == "Bay A"
    assert t_top.side == "TOP"

    t_bot = TargetConfig.model_validate(make_target_dict(side="BOT"))
    assert t_bot.side == "BOT"


def test_subfolder_pruning_rejects_max_depth_1_and_validates_fields(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Rejects max_depth: 1 whenever subfolder_prefixes or subfolder_date_format is set."""
    # subfolder_prefixes with max_depth=1 must fail
    with pytest.raises(ValidationError, match="max_depth: 1"):
        TargetConfig.model_validate(
            make_target_dict(
                max_depth=1,
                subfolder_prefixes=["machineA0id1[@$@]"],
            )
        )

    # subfolder_date_format with max_depth=1 must fail
    with pytest.raises(ValidationError, match="max_depth: 1"):
        TargetConfig.model_validate(
            make_target_dict(
                max_depth=1,
                subfolder_date_format="%Y-%m-%d-%H-%M",
            )
        )

    # Both with max_depth=1 must fail
    with pytest.raises(ValidationError, match="max_depth: 1"):
        TargetConfig.model_validate(
            make_target_dict(
                max_depth=1,
                subfolder_prefixes=["machineA0id1[@$@]"],
                subfolder_date_format="%Y-%m-%d-%H-%M",
            )
        )

    # Invalid prefix / date_format values must fail
    for bad_prefix in ("", "   ", "a/b", r"a\b", ".", ".."):
        with pytest.raises(ValidationError):
            TargetConfig.model_validate(
                make_target_dict(max_depth=2, subfolder_prefixes=[bad_prefix])
            )
    for bad_fmt in ("", "   ", "%Y/%m/%d", r"%Y\%m\%d", "literal-only", "%S", "%T", "%r", "%X", "%c", "%s"):
        with pytest.raises(ValidationError):
            TargetConfig.model_validate(
                make_target_dict(max_depth=2, subfolder_date_format=bad_fmt)
            )

    for good_fmt in ("%Y-%m-%d-%H-%M-%S", "%H-%M-%S.%f_%Y-%m-%d", "%Y-%m-%d-%H-%M-%-S"):
        t_good = TargetConfig.model_validate(
            make_target_dict(max_depth=2, subfolder_date_format=good_fmt)
        )
        assert t_good.subfolder_date_format == good_fmt

    # max_depth=2 and max_depth=None are accepted and prefixes deduplicated
    t_depth2 = TargetConfig.model_validate(
        make_target_dict(
            max_depth=2,
            subfolder_prefixes=["machineA0id1[@$@]", " machineA0id1[@$@] ", "lineB[@$@]"],
            subfolder_date_format="%Y-%m-%d-%H-%M",
        )
    )
    assert t_depth2.max_depth == 2
    assert t_depth2.subfolder_prefixes == ["machineA0id1[@$@]", "lineB[@$@]"]
    assert t_depth2.subfolder_date_format == "%Y-%m-%d-%H-%M"

    t_unlimited = TargetConfig.model_validate(
        make_target_dict(
            max_depth=None,
            subfolder_prefixes=["machineA0id1[@$@]"],
        )
    )
    assert t_unlimited.max_depth is None

    # daily_append=True combined with subfolder_* must fail
    with pytest.raises(ValidationError, match="daily_append"):
        TargetConfig.model_validate(
            make_target_dict(
                daily_append=True,
                min_age=None,
                max_depth=2,
                subfolder_prefixes=["machineA0id1[@$@]"],
            )
        )
    with pytest.raises(ValidationError, match="daily_append"):
        TargetConfig.model_validate(
            make_target_dict(
                daily_append=True,
                min_age=None,
                max_depth=2,
                subfolder_date_format="%Y-%m-%d-%H-%M",
            )
        )

    # min_age >= max_age must fail on TargetConfig and against GlobalConfig.max_age
    with pytest.raises(ValidationError, match="min_age"):
        TargetConfig.model_validate(make_target_dict(min_age="5m", max_age="5m"))
    with pytest.raises(ValidationError, match="min_age"):
        TargetConfig.model_validate(make_target_dict(min_age="10m", max_age="5m"))
    monkeypatch.setenv("SYNC_MAX_AGE", "1m")
    with pytest.raises(ValidationError, match="min_age"):
        AppConfig.model_validate(
            {"targets": [make_target_dict(min_age="90s", max_age=None)]}
        )
    assert STRFTIME_DIRECTIVE_RE.pattern


def test_max_clock_ahead_sec_validation(monkeypatch: pytest.MonkeyPatch) -> None:
    """max_clock_ahead_sec defaults to 60, accepts 0, and rejects negative values."""
    monkeypatch.delenv("MAX_CLOCK_AHEAD_SEC", raising=False)
    cfg_default = AppConfig.model_validate({"targets": [make_target_dict()]})
    assert cfg_default.global_.max_clock_ahead_sec == 60

    monkeypatch.setenv("MAX_CLOCK_AHEAD_SEC", "0")
    cfg_zero = AppConfig.model_validate({"targets": [make_target_dict()]})
    assert cfg_zero.global_.max_clock_ahead_sec == 0

    monkeypatch.setenv("MAX_CLOCK_AHEAD_SEC", "120")
    cfg_custom = AppConfig.model_validate({"targets": [make_target_dict()]})
    assert cfg_custom.global_.max_clock_ahead_sec == 120

    monkeypatch.setenv("MAX_CLOCK_AHEAD_SEC", "-1")
    with pytest.raises(ValidationError):
        AppConfig.model_validate({"targets": [make_target_dict()]})
