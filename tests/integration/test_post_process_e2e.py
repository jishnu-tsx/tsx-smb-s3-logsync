"""End-to-end tests: real rclone + real post-process-s3.sh + crash recovery."""

from __future__ import annotations

import csv
import gzip
import hashlib
import io
import json
import os
import shutil
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from log_sync.audit import AuditLogger
from log_sync.config import EXIT_OK, AppConfig, load_config
from log_sync.main import SyncScheduler
from log_sync.runner import CircuitBreaker, RcloneInvocation, SubprocessRunner, build_copy_invocation
from tests.conftest import make_app_config, make_target_dict

pytestmark = pytest.mark.skipif(
    shutil.which("rclone") is None or shutil.which("bash") is None,
    reason="rclone and bash binaries are required",
)

POST_PROCESS_SH = (
    Path(__file__).resolve().parents[2] / "src" / "log_sync" / "post-process-s3.sh"
)

_AWS_SHIM = """\
import hashlib, json, os, sys
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import unquote

ROOT = Path(__SIM_S3_ROOT__)

def _etag(p: Path) -> str:
    return '"' + hashlib.md5(p.read_bytes()).hexdigest() + '"'

def _mtime_iso(p: Path) -> str:
    dt = datetime.fromtimestamp(p.stat().st_mtime, tz=timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")

args = sys.argv[1:]
if args == ["--version"]:
    print("aws-cli/2.15.0 Python/3.11.0 Linux/6.0 source/x86_64")
    sys.exit(0)

# Strip optional --endpoint-url <val>
cleaned = []
i = 0
while i < len(args):
    if args[i] == "--endpoint-url":
        i += 2
        continue
    cleaned.append(args[i])
    i += 1
args = cleaned

if len(args) < 2 or args[0] != "s3api":
    sys.stderr.write(f"Unsupported aws args: {args}\\n")
    sys.exit(2)

op = args[1]
rest = args[2:]

def parse_flags(tokens):
    opts = {}
    k = 0
    while k < len(tokens):
        t = tokens[k]
        if t.startswith("--"):
            if k + 1 < len(tokens) and not tokens[k + 1].startswith("--"):
                opts[t] = tokens[k + 1]
                k += 2
            else:
                opts[t] = True
                k += 1
        else:
            k += 1
    return opts

opts = parse_flags(rest)

if "--generate-cli-skeleton" in opts:
    print(json.dumps({"IfNoneMatch": ""}))
    sys.exit(0)

if op == "list-objects-v2":
    bucket = opts["--bucket"]
    prefix = opts.get("--prefix", "")
    max_keys = int(opts.get("--max-keys", "1000"))
    token = opts.get("--continuation-token")
    bdir = ROOT / bucket
    items = []
    if bdir.is_dir():
        for p in sorted(bdir.rglob("*")):
            if p.is_file():
                rel = p.relative_to(bdir).as_posix()
                if rel.startswith(prefix):
                    items.append({
                        "Key": rel,
                        "Size": p.stat().st_size,
                        "LastModified": _mtime_iso(p),
                        "ETag": _etag(p),
                    })
    start = int(token) if token else 0
    page = items[start : start + max_keys]
    truncated = (start + max_keys) < len(items)
    out = {"IsTruncated": truncated, "KeyCount": len(page), "Contents": page}
    if truncated:
        out["NextContinuationToken"] = str(start + max_keys)
    print(json.dumps(out))
    sys.exit(0)

if op == "head-object":
    bucket = opts["--bucket"]
    key = opts["--key"]
    target = ROOT / bucket / key
    if not target.is_file():
        sys.exit(254)
    print(_etag(target))
    sys.exit(0)

if op == "put-object":
    bucket = opts["--bucket"]
    key = opts["--key"]
    body = Path(opts["--body"])
    target = ROOT / bucket / key
    if opts.get("--if-none-match") == "*" and target.exists():
        sys.stderr.write("PreconditionFailed\\n")
        sys.exit(254)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(body.read_bytes())
    print(json.dumps({"ETag": _etag(target)}))
    sys.exit(0)

if op == "copy-object":
    bucket = opts["--bucket"]
    key = opts["--key"]
    copy_src = unquote(opts["--copy-source"])
    src_bucket, src_key = copy_src.split("/", 1)
    src_path = ROOT / src_bucket / src_key
    if not src_path.is_file():
        sys.stderr.write(f"NoSuchKey: {copy_src}\\n")
        sys.exit(254)
    if "--copy-source-if-match" in opts:
        expected = opts["--copy-source-if-match"].strip('"')
        actual = _etag(src_path).strip('"')
        if expected != actual:
            sys.stderr.write("PreconditionFailed copy-source-if-match\\n")
            sys.exit(254)
    target = ROOT / bucket / key
    if opts.get("--if-none-match") == "*" and target.exists():
        sys.stderr.write("PreconditionFailed if-none-match\\n")
        sys.exit(254)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(src_path.read_bytes())
    print(json.dumps({"CopyObjectResult": {"ETag": _etag(target)}}))
    sys.exit(0)

sys.stderr.write(f"Unsupported s3api op: {op}\\n")
sys.exit(2)
"""

_YQ_SHIM = """\
import json, os, re, sys, yaml
from pathlib import Path

args = sys.argv[1:]
if args == ["--version"]:
    print("yq (https://github.com/mikefarah/yq/) version v4.44.1")
    sys.exit(0)

nul = False
null_input = False
is_json = False
positional = []
for a in args:
    if a == "-0":
        nul = True
    elif a == "-n":
        null_input = True
    elif a == "-r":
        pass
    elif a == "-p=json":
        is_json = True
    else:
        positional.append(a)

expr = positional[0]
doc_path = positional[1] if len(positional) > 1 else None

if null_input:
    # '"validation" | capture(strenv(DATE_PATTERN))'
    pat = os.environ.get("DATE_PATTERN", "")
    re.compile(pat)
    sys.exit(0)

raw = Path(doc_path).read_text(encoding="utf-8") if doc_path else sys.stdin.read()
data = json.loads(raw) if is_json else yaml.safe_load(raw)

def _tag(val):
    if val is None:
        return "!!null"
    if isinstance(val, bool):
        return "!!bool"
    if isinstance(val, list):
        return "!!seq"
    if isinstance(val, dict):
        return "!!map"
    if isinstance(val, (int, float)):
        return "!!int"
    return "!!str"

def _resolve(obj, path):
    cur = obj
    for part in path.split("."):
        m = re.match(r"^([^\\[]+)\\[(\\d+)\\]$", part)
        if m:
            key, idx = m.group(1), int(m.group(2))
            if not isinstance(cur, dict) or key not in cur:
                return None
            arr = cur[key]
            if not isinstance(arr, list) or idx >= len(arr):
                return None
            cur = arr[idx]
        else:
            if not isinstance(cur, dict) or part not in cur:
                return None
            cur = cur[part]
    return cur

def _emit(items):
    sep = "\\0" if nul else "\\n"
    out = sep.join(str(x) for x in items)
    if items:
        out += sep
    sys.stdout.write(out)

if expr == ".IfNoneMatch | tag":
    _emit([_tag(data.get("IfNoneMatch"))])
elif expr == ".targets | tag":
    _emit([_tag(data.get("targets"))])
elif expr == ".targets | length":
    _emit([len(data.get("targets") or [])])
elif expr == ".IsTruncated":
    _emit(["true" if data.get("IsTruncated") else "false"])
elif expr == ".NextContinuationToken":
    v = data.get("NextContinuationToken")
    _emit(["null" if v is None else v])
elif expr == ".modified_details.transferred_files[]?.s3_key // empty":
    tf = (data.get("modified_details") or {}).get("transferred_files") or []
    _emit([item["s3_key"] for item in tf if isinstance(item, dict) and item.get("s3_key")])
elif expr == '.modified_details.modified_after_utc // ""':
    v = (data.get("modified_details") or {}).get("modified_after_utc")
    _emit(["" if v is None else v])
elif expr.startswith(".Contents[]?"):
    contents = data.get("Contents") or []
    use_pat = "capture(strenv(DATE_PATTERN))" in expr
    pat = re.compile(os.environ.get("DATE_PATTERN", "")) if use_pat else None
    flat = []
    for item in contents:
        extracted = ""
        if use_pat and pat is not None:
            basename = item["Key"].split("/")[-1]
            m = pat.search(basename)
            extracted = m.group("date") if (m and "date" in m.groupdict()) else "__NO_MATCH__"
        flat.extend([item["Key"], item["Size"], item["LastModified"], item["ETag"], extracted])
    _emit(flat)
elif expr.endswith(" | tag"):
    path = expr[:-6].lstrip(".")
    _emit([_tag(_resolve(data, path))])
elif expr.endswith(' // "null"'):
    path = expr[:-10].lstrip(".")
    val = _resolve(data, path)
    _emit(["null" if val is None else val])
else:
    path = expr.lstrip(".")
    val = _resolve(data, path)
    if isinstance(val, bool):
        _emit(["true" if val else "false"])
    elif val is None:
        _emit(["null"])
    else:
        _emit([val])
"""


def _install_shims(tmp_path: Path) -> tuple[Path, Path]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    s3_root = tmp_path / "s3_store"
    s3_root.mkdir(parents=True, exist_ok=True)

    for name, body in (("aws", _AWS_SHIM.replace("__SIM_S3_ROOT__", repr(str(s3_root)))), ("yq", _YQ_SHIM)):
        p = bin_dir / name
        p.write_text(f"#!{sys.executable}\n{body}", encoding="utf-8")
        p.chmod(0o755)
    return bin_dir, s3_root


class _LocalSmbToS3Runner(SubprocessRunner):
    """SubprocessRunner that redirects rclone SMB->S3 remotes to local dirs inside tmp_path."""

    def __init__(self, smb_root: Path, s3_root: Path) -> None:
        super().__init__()
        self.smb_root = smb_root
        self.s3_root = s3_root

    def execute(
        self,
        invocation: RcloneInvocation,
        timeout_sec: int,
        missing_is_idle: bool,
        shutdown_event: threading.Event,
    ):
        # Rewrite src:<smb_rel> -> <smb_root>/<smb_rel> and dst:<bucket>/<key> -> <s3_root>/<bucket>/<key>
        src_rel = invocation.source_uri.removeprefix("src:")
        dst_rel = invocation.dest_uri.removeprefix("dst:")
        argv = list(invocation.argv)
        argv[2] = str(self.smb_root / src_rel)
        argv[3] = str(self.s3_root / dst_rel)
        (self.s3_root / dst_rel).mkdir(parents=True, exist_ok=True)

        env = dict(invocation.env)
        env["RCLONE_CONFIG_SRC_TYPE"] = "local"
        env["RCLONE_CONFIG_DST_TYPE"] = "local"

        rewritten = RcloneInvocation(
            argv=argv,
            env=env,
            redacted_argv=argv,
            source_uri=argv[2],
            dest_uri=argv[3],
            max_age=invocation.max_age,
            min_age=invocation.min_age,
            daily_append=invocation.daily_append,
        )
        return super().execute(
            rewritten,
            timeout_sec=timeout_sec,
            missing_is_idle=missing_is_idle,
            shutdown_event=shutdown_event,
        )


def _age_file(path: Path, age_seconds: float) -> None:
    mtime = time.time() - age_seconds
    os.utime(path, (mtime, mtime))


def _write_e2e_yaml(path: Path, targets: list[dict[str, Any]]) -> None:
    import yaml

    path.write_text(yaml.safe_dump({"targets": targets}, sort_keys=False), encoding="utf-8")


def _base_env(bin_dir: Path, s3_root: Path) -> dict[str, str]:
    return {
        "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
        "SIM_S3_ROOT": str(s3_root),
        "AWS_ACCESS_KEY_ID": "test-ak",
        "AWS_SECRET_ACCESS_KEY": "test-sk",
        "AWS_DEFAULT_REGION": "ap-south-1",
        "S3_BUCKET": "plant-raw-logs",
        "S3_PREFIX": "temp/jabil",
        "S3_DEST_PREFIX": "archive/plant1/lineA",
        "S3_REGION": "ap-south-1",
        "TIMEZONE": "Asia/Kolkata",
    }


def test_e2e_full_pipeline_all_layouts_idempotency_and_daily_append(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """E2E: real rclone -> temp S3_PREFIX -> real post-process-s3.sh -> S3_DEST_PREFIX."""
    bin_dir, s3_root = _install_shims(tmp_path)
    smb_root = tmp_path / "smb_shares"
    smb_root.mkdir()
    env = _base_env(bin_dir, s3_root)
    for k, v in env.items():
        monkeypatch.setenv(k, v)

    now_utc = datetime.now(timezone.utc)
    ist_now = now_utc.astimezone(ZoneInfo("Asia/Kolkata"))
    dmy_dir = ist_now.strftime("%d-%y-%m")
    ymd_dir = ist_now.strftime("%Y/%m/%d")
    iso_date = ist_now.strftime("%Y-%m-%d")

    # 1. gpx-solder-paste (flat dated folder, daily_append=true)
    gpx_file = smb_root / "shared" / "dd_yy_mm_drops" / dmy_dir / "paste.xml"
    gpx_file.parent.mkdir(parents=True, exist_ok=True)
    gpx_file.write_text("<log>v1</log>", encoding="utf-8")

    # 2. aoi (board_folders dated folder, daily_append=false)
    aoi_file1 = smb_root / "shared" / "per_board" / ymd_dir / "BOARD_01" / "img1.jpg"
    aoi_file1.parent.mkdir(parents=True, exist_ok=True)
    aoi_file1.write_bytes(b"jpg-1")
    _age_file(aoi_file1, 120)

    # 3. spi (static folder date_format=null, board_folders, daily_append=false)
    spi_file = smb_root / "shared" / "flat_backup_test" / "BOARD_99" / "spi.csv"
    spi_file.parent.mkdir(parents=True, exist_ok=True)
    spi_file.write_text("col1,col2\n1,2\n", encoding="utf-8")
    _age_file(spi_file, 120)

    cfg_path = tmp_path / "targets.yaml"
    _write_e2e_yaml(
        cfg_path,
        [
            make_target_dict(
                name="gpx-solder-paste",
                daily_append=True,
                smb_share="shared",
                smb_subpath="dd_yy_mm_drops",
                date_format="%d-%y-%m",
                rollover_window_min=0,
                max_depth=1,
                file_extensions=["xml", "csv"],
                min_age=None,
                polling_interval_sec=15,
            ),
            make_target_dict(
                name="aoi",
                daily_append=False,
                smb_share="shared",
                smb_subpath="per_board",
                date_format="%Y/%m/%d",
                rollover_window_min=0,
                max_depth=2,
                file_extensions=["jpg", "xml"],
                min_age="30s",
                polling_interval_sec=15,
            ),
            make_target_dict(
                name="spi",
                daily_append=False,
                smb_share="shared",
                smb_subpath="flat_backup_test",
                date_format=None,
                rollover_window_min=0,
                max_depth=2,
                file_extensions=["xml", "csv"],
                min_age="30s",
                polling_interval_sec=15,
            ),
        ],
    )
    monkeypatch.setenv("LOG_DIR", str(tmp_path / "logs"))
    monkeypatch.setenv("LOCK_FILE", str(tmp_path / "logs" / ".sync.lock"))
    cfg = load_config(cfg_path)
    audit = AuditLogger(Path(cfg.global_.log_dir), "e2e-1", 30, [])
    runner = _LocalSmbToS3Runner(smb_root, s3_root)

    # Cycle 1: uploads to temp/jabil/... and post-processes to archive/plant1/lineA/...
    sched1 = SyncScheduler(
        cfg, runner, audit, CircuitBreaker(), run_once=True, base_env=env, config_path=cfg_path
    )
    assert sched1.run() == EXIT_OK
    assert list((tmp_path / "logs" / "pending").glob("*.json")) == []

    dest_root = s3_root / "plant-raw-logs" / "archive" / "plant1" / "lineA"
    gpx_final = dest_root / "gpx-solder-paste" / iso_date / "paste.xml"
    aoi_final1 = dest_root / "aoi" / iso_date / "BOARD_01" / "img1.jpg"
    spi_final = dest_root / "spi" / iso_date / "BOARD_99" / "spi.csv"
    assert gpx_final.read_text(encoding="utf-8") == "<log>v1</log>"
    assert aoi_final1.read_bytes() == b"jpg-1"
    assert spi_final.read_text(encoding="utf-8") == "col1,col2\n1,2\n"

    manifests_1 = sorted((dest_root / "_manifests").glob("source-*.csv.gz"))
    assert len(manifests_1) == 3
    all_rows: list[dict[str, str]] = []
    for mf in manifests_1:
        with gzip.open(mf, "rt", encoding="utf-8") as gz:
            all_rows.extend(csv.DictReader(gz))
    assert {r["machine_name"] for r in all_rows} == {"gpx-solder-paste", "aoi", "spi"}

    # Cycle 2: no changes -> 0 new manifests, no errors
    sched2 = SyncScheduler(
        cfg, runner, audit, CircuitBreaker(), run_once=True, base_env=env, config_path=cfg_path
    )
    assert sched2.run() == EXIT_OK
    manifests_2 = sorted((dest_root / "_manifests").glob("source-*.csv.gz"))
    assert len(manifests_2) == 3

    # Cycle 3: daily_append file updated + new file added to existing AOI board folder
    gpx_file.write_text("<log>v1-appended</log>", encoding="utf-8")
    aoi_file2 = aoi_file1.parent / "img2.jpg"
    aoi_file2.write_bytes(b"jpg-2")
    _age_file(aoi_file2, 120)

    sched3 = SyncScheduler(
        cfg, runner, audit, CircuitBreaker(), run_once=True, base_env=env, config_path=cfg_path
    )
    assert sched3.run() == EXIT_OK
    assert gpx_final.read_text(encoding="utf-8") == "<log>v1-appended</log>"
    assert (dest_root / "aoi" / iso_date / "BOARD_01" / "img2.jpg").read_bytes() == b"jpg-2"


def test_e2e_crash_recovery_after_and_during_rclone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """E2E: crash after rclone copy and mid-rclone both recover to actual destination prefix."""
    bin_dir, s3_root = _install_shims(tmp_path)
    smb_root = tmp_path / "smb_shares"
    smb_root.mkdir()
    env = _base_env(bin_dir, s3_root)
    for k, v in env.items():
        monkeypatch.setenv(k, v)

    ist_now = datetime.now(timezone.utc).astimezone(ZoneInfo("Asia/Kolkata"))
    ymd_dir = ist_now.strftime("%Y/%m/%d")
    iso_date = ist_now.strftime("%Y-%m-%d")

    aoi_file = smb_root / "shared" / "per_board" / ymd_dir / "BOARD_CRASH" / "ok.xml"
    aoi_file.parent.mkdir(parents=True, exist_ok=True)
    aoi_file.write_text("<board/>", encoding="utf-8")
    _age_file(aoi_file, 120)

    # Failing post-process script simulates process death right after rclone finishes
    fail_pp = tmp_path / "fail_pp.sh"
    fail_pp.write_text("#!/usr/bin/env bash\nexit 1\n", encoding="utf-8")
    fail_pp.chmod(0o755)

    cfg_path = tmp_path / "targets.yaml"
    _write_e2e_yaml(
        cfg_path,
        [
            make_target_dict(
                name="aoi",
                daily_append=False,
                smb_share="shared",
                smb_subpath="per_board",
                date_format="%Y/%m/%d",
                rollover_window_min=0,
                max_depth=2,
                file_extensions=["xml"],
                min_age="30s",
                polling_interval_sec=15,
            )
        ],
    )
    monkeypatch.setenv("LOG_DIR", str(tmp_path / "logs"))
    monkeypatch.setenv("LOCK_FILE", str(tmp_path / "logs" / ".sync.lock"))
    monkeypatch.setenv("POST_PROCESS_SCRIPT", str(fail_pp))

    cfg_fail = load_config(cfg_path)
    audit = AuditLogger(Path(cfg_fail.global_.log_dir), "crash-1", 30, [])
    runner = _LocalSmbToS3Runner(smb_root, s3_root)
    sched_fail = SyncScheduler(
        cfg_fail, runner, audit, CircuitBreaker(), run_once=True, base_env=env, config_path=cfg_path
    )
    assert sched_fail.run() == EXIT_OK

    # File is in temp prefix, NOT yet in actual destination, and pending JSON exists
    temp_obj = s3_root / "plant-raw-logs" / "temp" / "jabil" / "aoi" / "shared" / "per_board" / ymd_dir / "BOARD_CRASH" / "ok.xml"
    final_obj = s3_root / "plant-raw-logs" / "archive" / "plant1" / "lineA" / "aoi" / iso_date / "BOARD_CRASH" / "ok.xml"
    assert temp_obj.is_file()
    assert not final_obj.exists()
    pending_files = list((tmp_path / "logs" / "pending").glob("*.json"))
    assert len(pending_files) == 1

    # Also simulate a mid-rclone crash (rclone_started, empty transferred_files) for a 2nd file already in temp S3
    mid_crash_temp = s3_root / "plant-raw-logs" / "temp" / "jabil" / "aoi" / "shared" / "per_board" / ymd_dir / "BOARD_MID" / "mid.xml"
    mid_crash_temp.parent.mkdir(parents=True, exist_ok=True)
    mid_crash_temp.write_text("<mid/>", encoding="utf-8")
    mid_pending = tmp_path / "logs" / "pending" / "20261217T000000000000Z_aoi_deadbeef.json"
    mid_pending.write_text(
        json.dumps(
            {
                "cycle_id": "20261217T000000000000Z_aoi_deadbeef",
                "state": "rclone_started",
                "target_name": "aoi",
                "temp_source_prefix": "temp/jabil/aoi/shared/per_board",
                "temp_cycle_prefix": f"temp/jabil/aoi/shared/per_board/{ymd_dir}",
                "modified_details": {
                    "modified_after_utc": "2020-01-01T00:00:00Z",
                    "transferred_files": [],
                },
            }
        ),
        encoding="utf-8",
    )

    # Restart with real post-process-s3.sh; startup recovery copies BOTH without needing new rclone transfers
    monkeypatch.setenv("POST_PROCESS_SCRIPT", str(POST_PROCESS_SH))
    cfg_recover = load_config(cfg_path)
    sched_recover = SyncScheduler(
        cfg_recover,
        runner,
        audit,
        CircuitBreaker(),
        run_once=True,
        base_env=env,
        config_path=cfg_path,
    )
    assert sched_recover.run() == EXIT_OK
    assert final_obj.read_text(encoding="utf-8") == "<board/>"
    mid_final = s3_root / "plant-raw-logs" / "archive" / "plant1" / "lineA" / "aoi" / iso_date / "BOARD_MID" / "mid.xml"
    assert mid_final.read_text(encoding="utf-8") == "<mid/>"
    assert list((tmp_path / "logs" / "pending").glob("*.json")) == []


def test_e2e_optional_plan_bay_side_and_filename_date_pattern(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """E2E: optional plan_no/bay_no/side and filename date_pattern resolve final paths accurately."""
    bin_dir, s3_root = _install_shims(tmp_path)
    smb_root = tmp_path / "smb_shares"
    smb_root.mkdir()
    env = _base_env(bin_dir, s3_root)
    for k, v in env.items():
        monkeypatch.setenv(k, v)

    log_file = smb_root / "shared" / "flat_drop" / "log_2026-12-16_board7.xml"
    log_file.parent.mkdir(parents=True, exist_ok=True)
    log_file.write_text("<ok/>", encoding="utf-8")
    _age_file(log_file, 120)

    cfg_path = tmp_path / "targets.yaml"
    _write_e2e_yaml(
        cfg_path,
        [
            make_target_dict(
                name="spi_hier",
                daily_append=False,
                smb_share="shared",
                smb_subpath="flat_drop",
                date_format=None,
                date_pattern=r"_(?P<date>\d{4}-\d{2}-\d{2})_",
                plan_no="P1",
                bay_no="B2",
                side="TOP",
                max_depth=1,
                file_extensions=["xml"],
                min_age="30s",
                polling_interval_sec=15,
            )
        ],
    )
    monkeypatch.setenv("LOG_DIR", str(tmp_path / "logs"))
    monkeypatch.setenv("LOCK_FILE", str(tmp_path / "logs" / ".sync.lock"))
    monkeypatch.setenv("POST_PROCESS_SCRIPT", str(POST_PROCESS_SH))
    cfg = load_config(cfg_path)
    audit = AuditLogger(Path(cfg.global_.log_dir), "hier-1", 30, [])
    runner = _LocalSmbToS3Runner(smb_root, s3_root)

    sched = SyncScheduler(
        cfg, runner, audit, CircuitBreaker(), run_once=True, base_env=env, config_path=cfg_path
    )
    assert sched.run() == EXIT_OK

    expected = (
        s3_root
        / "plant-raw-logs"
        / "archive"
        / "plant1"
        / "lineA"
        / "P1"
        / "B2"
        / "TOP"
        / "spi_hier"
        / "2026-12-16"
        / "log_2026-12-16_board7.xml"
    )
    assert expected.read_text(encoding="utf-8") == "<ok/>"
