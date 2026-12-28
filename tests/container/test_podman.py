"""Podman containerization and deployment verification tests."""

from __future__ import annotations

import json
import shutil
import subprocess
import time
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
from pathlib import Path

import pytest
import yaml

pytestmark = pytest.mark.skipif(
    shutil.which("podman") is None,
    reason="podman binary not installed",
)

IMAGE_TAG = "localhost/smb-s3-log-sync:test"
PROJECT_ROOT = Path(__file__).resolve().parents[2]


def _write_test_config(
    config_dir: Path,
    *,
    password_obscured: str = "OBSCURED_TEST_PW",
    ip: str = "127.0.0.1",
    port: int = 1,
    contimeout_sec: int = 5,
    timeout_sec: int = 30,
) -> Path:
    config_dir.mkdir(parents=True, exist_ok=True)
    cfg = {
        "targets": [
            {
                "name": "test_pc_01",
                "plant_name": "plant1",
                "bay_name": "bay1",
                "side": "TOP",
                "enabled": True,
                "daily_append": False,
                "ip": ip,
                "port": port,
                "domain": None,
                "username": "local_user",
                "password_obscured": password_obscured,
                "smb_share": "LogsShare",
                "smb_subpath": "output",
                "date_format": None,
                "rollover_window_min": 0,
                "max_depth": 1,
                "file_extensions": ["log"],
                "exclude_patterns": [],
                "polling_interval_sec": 30,
                "max_age": None,
                "min_age": "10s",
                "bwlimit": "1M",
                "transfers": 1,
                "checkers": 2,
                "contimeout_sec": contimeout_sec,
                "idle_timeout_sec": 10,
                "timeout_sec": timeout_sec,
            }
        ],
    }
    cfg_path = config_dir / "targets.yaml"
    cfg_path.write_text(yaml.safe_dump(cfg), encoding="utf-8")
    return cfg_path


def _hardened_run_args(config_dir: Path, logs_dir: Path) -> list[str]:
    return [
        "podman",
        "run",
        "--rm",
        "--userns=keep-id:uid=1000,gid=1000",
        "--read-only",
        "--tmpfs",
        "/tmp:rw,noexec,nosuid,size=64m",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges:true",
        "-v",
        f"{config_dir}:/app/config:ro,z",
        "-v",
        f"{logs_dir}:/app/logs:rw,z",
    ]


@pytest.fixture(scope="session")
def container_image() -> str:
    """Build the container image once for all Podman tests."""
    proc = subprocess.run(
        ["podman", "build", "-f", "Containerfile", "-t", IMAGE_TAG, "."],
        cwd=PROJECT_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        pytest.fail(f"podman build failed:\n{proc.stdout}\n{proc.stderr}")
    return IMAGE_TAG


def test_1_nonroot_rclone_tmp_env_and_tzdb(container_image: str) -> None:
    """Verify UID 1000, writable /tmp env vars, rclone v1.76+, and ZoneInfo('Asia/Kolkata')."""
    script = (
        "import os, subprocess; from zoneinfo import ZoneInfo; "
        "assert os.getuid() == 1000; "
        "assert os.environ['HOME'] == '/tmp'; "
        "assert os.environ['XDG_CONFIG_HOME'] == '/tmp/rclone-config'; "
        "out = subprocess.check_output(['rclone', '--version'], text=True); "
        "assert 'v1.76' in out, out; "
        "tz = ZoneInfo('Asia/Kolkata'); "
        "print('OK', tz.key)"
    )
    proc = subprocess.run(
        [
            "podman",
            "run",
            "--rm",
            "--entrypoint",
            "python",
            container_image,
            "-c",
            script,
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"{proc.stdout}\n{proc.stderr}"
    assert "OK Asia/Kolkata" in proc.stdout


def test_2_no_secrets_baked_into_image(container_image: str) -> None:
    """Assert /app/.env and /app/config/targets.yaml do not exist inside the image."""
    script = (
        "import os; "
        "assert not os.path.exists('/app/.env'); "
        "assert not os.path.exists('/app/config/targets.yaml'); "
        "print('CLEAN')"
    )
    proc = subprocess.run(
        [
            "podman",
            "run",
            "--rm",
            "--entrypoint",
            "python",
            container_image,
            "-c",
            script,
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert "CLEAN" in proc.stdout


def test_3_readonly_rootfs_validate_only(
    container_image: str, tmp_path: Path
) -> None:
    """Hardened read-only rootfs --validate-only requires S3_BUCKET/S3_PREFIX and exits 0 without AWS keys."""
    cfg_dir = tmp_path / "config"
    logs_dir = tmp_path / "logs"
    logs_dir.mkdir()
    _write_test_config(cfg_dir)

    # Without S3_BUCKET / S3_PREFIX -> exit 10
    proc_missing_s3 = subprocess.run(
        [
            *_hardened_run_args(cfg_dir, logs_dir),
            container_image,
            "--config",
            "/app/config/targets.yaml",
            "--validate-only",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_missing_s3.returncode == 10, proc_missing_s3.stderr

    # With S3_BUCKET and S3_PREFIX -> exit 0 even without AWS keys
    cmd = [
        *_hardened_run_args(cfg_dir, logs_dir),
        "-e",
        "S3_BUCKET=test-bucket",
        "-e",
        "S3_PREFIX=plant/line1",
        container_image,
        "--config",
        "/app/config/targets.yaml",
        "--validate-only",
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    assert proc.returncode == 0, f"{proc.stdout}\n{proc.stderr}"


def test_4_env_vars_and_missing_secret_fail_fast(
    container_image: str, tmp_path: Path
) -> None:
    """Missing AWS keys fail fast on --once, allow --dry-run, and support mounted ~/.aws CLI creds."""
    cfg_dir = tmp_path / "config"
    logs_dir = tmp_path / "logs"
    aws_dir = tmp_path / "aws"
    logs_dir.mkdir()
    aws_dir.mkdir()
    _write_test_config(cfg_dir)

    # Missing AWS keys & no ~/.aws on live --once -> exit 10
    cmd_no_aws = [
        *_hardened_run_args(cfg_dir, logs_dir),
        "-e",
        "SYNC_MAX_AGE=12h",
        "-e",
        "S3_BUCKET=test-bucket",
        "-e",
        "S3_PREFIX=plant/line1",
        container_image,
        "--config",
        "/app/config/targets.yaml",
        "--once",
    ]
    proc_no_aws = subprocess.run(cmd_no_aws, capture_output=True, text=True, check=False)
    assert proc_no_aws.returncode == 10, proc_no_aws.stderr

    # Missing AWS keys on --dry-run --once -> allowed (exit 0)
    cmd_dry = [
        *_hardened_run_args(cfg_dir, logs_dir),
        "-e",
        "SYNC_MAX_AGE=12h",
        "-e",
        "S3_BUCKET=test-bucket",
        "-e",
        "S3_PREFIX=plant/line1",
        container_image,
        "--config",
        "/app/config/targets.yaml",
        "--dry-run",
        "--once",
    ]
    proc_dry = subprocess.run(cmd_dry, capture_output=True, text=True, check=False)
    assert proc_dry.returncode == 0, f"{proc_dry.stdout}\n{proc_dry.stderr}"

    # Mounted ~/.aws/credentials on live --once without AWS env vars -> allowed (exit 0)
    (aws_dir / "credentials").write_text(
        "[default]\naws_access_key_id=AKIA_CLI\naws_secret_access_key=SEC_CLI\n",
        encoding="utf-8",
    )
    cmd_cli = [
        *_hardened_run_args(cfg_dir, logs_dir),
        "-v",
        f"{aws_dir}:/tmp/.aws:ro,z",
        "-e",
        "S3_BUCKET=test-bucket",
        "-e",
        "S3_PREFIX=plant/line1",
        container_image,
        "--config",
        "/app/config/targets.yaml",
        "--once",
    ]
    proc_cli = subprocess.run(cmd_cli, capture_output=True, text=True, check=False)
    assert proc_cli.returncode == 0, f"{proc_cli.stdout}\n{proc_cli.stderr}"

    # Invalid SYNC_MAX_AGE=0h on --validate-only -> exit 10
    cmd_bad_age = [
        *_hardened_run_args(cfg_dir, logs_dir),
        "-e",
        "S3_BUCKET=test-bucket",
        "-e",
        "S3_PREFIX=plant/line1",
        "-e",
        "MAX_CONCURRENT_PER_IP=2",
        "-e",
        "SYNC_MAX_AGE=0h",
        container_image,
        "--config",
        "/app/config/targets.yaml",
        "--validate-only",
    ]
    proc_bad_age = subprocess.run(cmd_bad_age, capture_output=True, text=True, check=False)
    assert proc_bad_age.returncode == 10, proc_bad_age.stderr


def test_5_host_log_persistence_truncating_lock_and_redaction(
    container_image: str, tmp_path: Path
) -> None:
    """Host logs persist, lock is single-line, and secrets are redacted."""
    cfg_dir = tmp_path / "config"
    logs_dir = tmp_path / "logs"
    logs_dir.mkdir()
    smb_pw = "OBSCURED_HOST_SECRET_99"
    _write_test_config(
        cfg_dir,
        password_obscured=smb_pw,
        ip="127.0.0.1",
        port=1,
        contimeout_sec=5,
        timeout_sec=30,
    )

    aws_id = "AKIADUMMYTESTKEY99"
    aws_secret = "DUMMYSECRETACCESSKEY99"

    cmd = [
        *_hardened_run_args(cfg_dir, logs_dir),
        "-e",
        "S3_BUCKET=test-bucket",
        "-e",
        "S3_PREFIX=plant/line1",
        "-e",
        f"AWS_ACCESS_KEY_ID={aws_id}",
        "-e",
        f"AWS_SECRET_ACCESS_KEY={aws_secret}",
        container_image,
        "--config",
        "/app/config/targets.yaml",
        "--once",
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    assert proc.returncode == 0, f"{proc.stdout}\n{proc.stderr}"

    now_local = datetime.now(ZoneInfo("Asia/Kolkata"))
    csv_path = logs_dir / f"audit-{now_local.strftime('%Y-%m-%d')}.csv"
    jsonl_path = logs_dir / "runs" / f"{now_local.strftime('%Y-%m-%d')}.jsonl"
    lock_path = logs_dir / ".sync.lock"

    assert csv_path.is_file()
    assert jsonl_path.is_file()
    assert lock_path.is_file()
    assert len(lock_path.read_text(encoding="utf-8").splitlines()) == 1

    csv_text = csv_path.read_text(encoding="utf-8")
    jsonl_text = jsonl_path.read_text(encoding="utf-8")
    for text in (csv_text, jsonl_text):
        assert smb_pw not in text
        assert aws_id not in text
        assert aws_secret not in text


def test_6_cross_container_lock_and_shared_z_volume(
    container_image: str, tmp_path: Path
) -> None:
    """Concurrent --validate-only exits 0 while locked, and concurrent --once exits 11."""
    cfg_dir = tmp_path / "config"
    logs_dir = tmp_path / "logs"
    logs_dir.mkdir()
    _write_test_config(cfg_dir)

    holder_script = (
        "import time; from pathlib import Path; "
        "from log_sync.main import SingleInstanceLock; "
        "lock = SingleInstanceLock(Path('/app/logs/.sync.lock')); "
        "lock.acquire(); "
        "Path('/app/logs/.holder_ready').write_text('ready'); "
        "time.sleep(10)"
    )
    holder_cmd = [
        "podman",
        "run",
        "-d",
        "--rm",
        "--userns=keep-id:uid=1000,gid=1000",
        "--read-only",
        "--tmpfs",
        "/tmp:rw,noexec,nosuid,size=64m",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges:true",
        "-v",
        f"{cfg_dir}:/app/config:ro,z",
        "-v",
        f"{logs_dir}:/app/logs:rw,z",
        "--entrypoint",
        "python",
        container_image,
        "-c",
        holder_script,
    ]
    cid = subprocess.check_output(holder_cmd, text=True).strip()
    try:
        ready_marker = logs_dir / ".holder_ready"
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline and not ready_marker.exists():
            time.sleep(0.1)
        assert ready_marker.exists(), "Holder container did not acquire lock in time"

        # Container B: --validate-only must succeed (exit 0) on shared :ro,z/:rw,z mounts
        proc_b = subprocess.run(
            [
                *_hardened_run_args(cfg_dir, logs_dir),
                "-e",
                "S3_BUCKET=test-bucket",
                "-e",
                "S3_PREFIX=plant/line1",
                container_image,
                "--config",
                "/app/config/targets.yaml",
                "--validate-only",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc_b.returncode == 0, proc_b.stderr

        # Container C: --once must fail with EXIT_LOCK_HELD (11)
        proc_c = subprocess.run(
            [
                *_hardened_run_args(cfg_dir, logs_dir),
                "-e",
                "S3_BUCKET=test-bucket",
                "-e",
                "S3_PREFIX=plant/line1",
                "-e",
                "AWS_ACCESS_KEY_ID=AKIA_LOCK",
                "-e",
                "AWS_SECRET_ACCESS_KEY=SEC_LOCK",
                container_image,
                "--config",
                "/app/config/targets.yaml",
                "--once",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc_c.returncode == 11, f"{proc_c.stdout}\n{proc_c.stderr}"
    finally:
        subprocess.run(["podman", "stop", "-t", "1", cid], capture_output=True, check=False)


def test_7_clean_sigterm_shutdown(container_image: str, tmp_path: Path) -> None:
    """Detached container exits cleanly with code 0 on `podman stop -t 10`."""
    cfg_dir = tmp_path / "config"
    logs_dir = tmp_path / "logs"
    logs_dir.mkdir()
    _write_test_config(cfg_dir, ip="127.0.0.1", port=1, contimeout_sec=5, timeout_sec=30)

    run_cmd = [
        "podman",
        "run",
        "-d",
        "--userns=keep-id:uid=1000,gid=1000",
        "--read-only",
        "--tmpfs",
        "/tmp:rw,noexec,nosuid,size=64m",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges:true",
        "-v",
        f"{cfg_dir}:/app/config:ro,z",
        "-v",
        f"{logs_dir}:/app/logs:rw,z",
        "-e",
        "S3_BUCKET=test-bucket",
        "-e",
        "S3_PREFIX=plant/line1",
        "-e",
        "AWS_ACCESS_KEY_ID=AKIA_TERM",
        "-e",
        "AWS_SECRET_ACCESS_KEY=SEC_TERM",
        container_image,
        "--config",
        "/app/config/targets.yaml",
    ]
    cid = subprocess.check_output(run_cmd, text=True).strip()
    try:
        time.sleep(2.0)
        stop_proc = subprocess.run(
            ["podman", "stop", "-t", "10", cid],
            capture_output=True,
            text=True,
            check=False,
        )
        assert stop_proc.returncode == 0, stop_proc.stderr

        inspect_out = subprocess.check_output(["podman", "inspect", cid], text=True)
        info = json.loads(inspect_out)
        exit_code = info[0]["State"]["ExitCode"]
        assert exit_code == 0, f"Expected clean exit 0, got {exit_code}"
    finally:
        subprocess.run(["podman", "rm", "-f", cid], capture_output=True, check=False)


def test_8_encrypted_env_decrypted_by_envinit(
    container_image: str, tmp_path: Path
) -> None:
    """Container entrypoint envinit reveals <8-char-salt>+<obscured> AWS and S3 env vars."""
    cfg_dir = tmp_path / "config"
    logs_dir = tmp_path / "logs"
    logs_dir.mkdir()
    _write_test_config(cfg_dir, ip="127.0.0.1", port=1, contimeout_sec=5, timeout_sec=30)

    def _obscure_in_container(plain: str, salt: str) -> str:
        out = subprocess.check_output(
            [
                "podman",
                "run",
                "--rm",
                "--entrypoint",
                "rclone",
                container_image,
                "obscure",
                plain,
            ],
            text=True,
        ).strip()
        return f"{salt}+{out}"

    aws_id = "AKIADUMMYENCKEY88"
    aws_secret = "DUMMYSECRETENCKEY88"
    env_file = tmp_path / ".env"
    env_file.write_text(
        "\n".join(
            [
                f"S3_BUCKET={_obscure_in_container('test-bucket', 's3salt01')}",
                f"S3_PREFIX={_obscure_in_container('plant/line1', 's3salt02')}",
                f"AWS_ACCESS_KEY_ID={_obscure_in_container(aws_id, 'awskey01')}",
                f"AWS_SECRET_ACCESS_KEY={_obscure_in_container(aws_secret, 'awssec02')}",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    cmd = [
        *_hardened_run_args(cfg_dir, logs_dir),
        "--env-file",
        str(env_file),
        container_image,
        "--config",
        "/app/config/targets.yaml",
        "--once",
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    assert proc.returncode == 0, f"{proc.stdout}\n{proc.stderr}"
    assert "s3_prefix=test-bucket/plant/line1" in proc.stdout

    now_local = datetime.now(ZoneInfo("Asia/Kolkata"))
    csv_text = (logs_dir / f"audit-{now_local.strftime('%Y-%m-%d')}.csv").read_text(encoding="utf-8")
    jsonl_text = (logs_dir / "runs" / f"{now_local.strftime('%Y-%m-%d')}.jsonl").read_text(encoding="utf-8")
    for text in (csv_text, jsonl_text):
        assert aws_id not in text
        assert aws_secret not in text
