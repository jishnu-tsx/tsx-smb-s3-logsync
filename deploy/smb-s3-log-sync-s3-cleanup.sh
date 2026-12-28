#!/usr/bin/env bash
set -euo pipefail

# =============================================================================
# Configurable Settings (override via environment or sed at install time)
# =============================================================================
APP_DIR="${APP_DIR:-}"
ENV_FILE="${ENV_FILE:-}"
ENVINIT_BIN="${ENVINIT_BIN:-}"

S3_DELETE_MIN_AGE="${S3_DELETE_MIN_AGE:-24h}"
CHECKERS="${CHECKERS:-8}"
TRANSFERS="${TRANSFERS:-8}"
CONTIMEOUT_SEC="${CONTIMEOUT_SEC:-15}"
IDLE_TIMEOUT_SEC="${IDLE_TIMEOUT_SEC:-60}"
DRY_RUN="${DRY_RUN:-0}"
USE_MTIME="${USE_MTIME:-0}"

# =============================================================================
# Resolve APP_DIR, .env, and re-exec via bin/envinit if available
# =============================================================================
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
if [[ -z "$APP_DIR" ]]; then
    if [[ -f "${SCRIPT_DIR}/../.env" ]]; then
        APP_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
    else
        APP_DIR="/home/4515283/smb-s3-poller/smb-s3-log-sync"
    fi
fi

ENV_FILE="${ENV_FILE:-${APP_DIR}/.env}"
ENVINIT_BIN="${ENVINIT_BIN:-${APP_DIR}/bin/envinit}"

usage() {
    cat <<'EOF'
Usage: smb-s3-log-sync-s3-cleanup.sh [OPTIONS]

Recursively delete S3 objects older than MIN_AGE (default: 24h) under
s3://<S3_BUCKET>/<S3_PREFIX>/ across all plants, bays, sides, and machines.

Options:
  -n, --dry-run            Trial run; log objects that would be deleted without deleting
      --min-age DURATION   Minimum object age to delete (e.g. 24h, 48h, 2d; default: 24h)
      --use-mtime          Compare source SMB mtime metadata (x-amz-meta-mtime) instead of
                           S3 server LastModified (slower: requires per-object HEAD)
      --env-file PATH      Path to .env file (default: <APP_DIR>/.env)
  -h, --help               Show this help message
EOF
}

ORIG_ARGS=("$@")
while [[ $# -gt 0 ]]; do
    case "$1" in
        -n|--dry-run)
            DRY_RUN=1
            shift
            ;;
        --min-age)
            if [[ $# -lt 2 || -z "${2:-}" ]]; then
                echo "ERROR: --min-age requires a duration argument (e.g. 24h)" >&2
                exit 2
            fi
            S3_DELETE_MIN_AGE="$2"
            shift 2
            ;;
        --min-age=*)
            S3_DELETE_MIN_AGE="${1#*=}"
            shift
            ;;
        --use-mtime)
            USE_MTIME=1
            shift
            ;;
        --env-file)
            if [[ $# -lt 2 || -z "${2:-}" ]]; then
                echo "ERROR: --env-file requires a path argument" >&2
                exit 2
            fi
            ENV_FILE="$2"
            shift 2
            ;;
        --env-file=*)
            ENV_FILE="${1#*=}"
            shift
            ;;
        -h|--help)
            usage
            exit 0
            ;;
        *)
            echo "ERROR: Unknown option: $1" >&2
            usage >&2
            exit 2
            ;;
    esac
done

if [[ ! -r "$ENV_FILE" ]]; then
    echo "ERROR: Cannot read env file '$ENV_FILE'" >&2
    exit 10
fi

# Re-exec under bin/envinit so any <8-char-salt>+<rclone_obscured> secrets/values
# (S3_BUCKET, S3_PREFIX, AWS keys, S3_ENDPOINT) are decrypted strictly in memory.
if [[ "${_ENVINIT_LOADED:-0}" != "1" ]]; then
    if [[ -x "$ENVINIT_BIN" ]]; then
        export _ENVINIT_LOADED=1
        export APP_DIR ENV_FILE ENVINIT_BIN S3_DELETE_MIN_AGE DRY_RUN USE_MTIME
        exec "$ENVINIT_BIN" --env-file "$ENV_FILE" "$0" "${ORIG_ARGS[@]}"
    fi

    # Fallback parser when bin/envinit is absent (safe line-by-line, no eval/source)
    while IFS= read -r raw_line || [[ -n "$raw_line" ]]; do
        line="${raw_line%$'\r'}"
        line="${line#"${line%%[![:space:]]*}"}"
        [[ -z "$line" || "${line:0:1}" == "#" ]] && continue
        [[ "$line" == export[[:space:]]* ]] && line="${line#export}" && line="${line#"${line%%[![:space:]]*}"}"
        [[ "$line" != *=* ]] && continue
        key="${line%%=*}"
        val="${line#*=}"
        key="${key%"${key##*[![:space:]]}"}"
        [[ ! "$key" =~ ^[A-Za-z_][A-Za-z0-9_]*$ ]] && continue
        if [[ ${#val} -ge 2 ]]; then
            if [[ ( "${val:0:1}" == '"' && "${val: -1}" == '"' ) || ( "${val:0:1}" == "'" && "${val: -1}" == "'" ) ]]; then
                val="${val:1:${#val}-2}"
            fi
        fi
        if [[ -z "${!key+x}" ]]; then
            export "$key=$val"
        fi
    done < "$ENV_FILE"
fi

# =============================================================================
# Paths, Logging, and Single-Run Lock
# =============================================================================
if [[ -z "${STATE_DIR:-}" ]]; then
    if (( EUID == 0 )); then
        STATE_DIR="/run/smb-s3-log-sync-s3-cleanup"
    else
        STATE_DIR="${XDG_RUNTIME_DIR:-/tmp}/smb-s3-log-sync-s3-cleanup"
    fi
fi
CLEANUP_LOG="${CLEANUP_LOG:-$([[ $EUID -eq 0 ]] && echo /var/log/smb-s3-log-sync-s3-cleanup.log || echo "${STATE_DIR}/s3-cleanup.log")}"
LOCK_FILE="${STATE_DIR}/cleanup.lock"
LOG_TAG="smb-s3-log-sync-s3-cleanup"

mkdir -p "$STATE_DIR"
chmod 0700 "$STATE_DIR"
mkdir -p "$(dirname "$CLEANUP_LOG")"

log_msg() {
    local level=$1
    shift
    local ts
    ts=$(date -u '+%Y-%m-%dT%H:%M:%SZ')
    local line="${ts} [${level}] $*"
    printf '%s\n' "$line" >> "$CLEANUP_LOG"
    if [[ -t 1 || "$DRY_RUN" == "1" ]]; then
        printf '%s\n' "$line"
    fi
    if command -v logger >/dev/null 2>&1; then
        case "$level" in
            ERROR) logger -t "$LOG_TAG" -p daemon.err -- "$*" ;;
            WARN)  logger -t "$LOG_TAG" -p daemon.warning -- "$*" ;;
            *)     logger -t "$LOG_TAG" -p daemon.info -- "$*" ;;
        esac
    fi
}

exec 9>"$LOCK_FILE"
if ! flock -n 9; then
    log_msg WARN "Previous S3 cleanup run is still holding lock '$LOCK_FILE'; skipping."
    exit 0
fi

# =============================================================================
# Validate & Normalize S3 Config (matches log_sync.config.S3Config)
# =============================================================================
trim_str() {
    local s="$1"
    s="${s#"${s%%[![:space:]]*}"}"
    s="${s%"${s##*[![:space:]]}"}"
    printf '%s' "$s"
}

MIN_AGE=$(trim_str "$S3_DELETE_MIN_AGE" | tr '[:upper:]' '[:lower:]')
if [[ ! "$MIN_AGE" =~ ^([0-9]+)([smhd])$ ]] || (( 10#${BASH_REMATCH[1]} <= 0 )); then
    log_msg ERROR "Invalid S3_DELETE_MIN_AGE='$S3_DELETE_MIN_AGE'; expected positive <int>[s|m|h|d] (e.g. 24h)."
    exit 10
fi

S3_BUCKET=$(trim_str "${S3_BUCKET:-}")
if [[ -z "$S3_BUCKET" || "$S3_BUCKET" == *"/"* || "$S3_BUCKET" == *"\\"* || "$S3_BUCKET" =~ [[:space:]] ]]; then
    log_msg ERROR "Invalid or missing S3_BUCKET in '$ENV_FILE'."
    exit 10
fi

# Normalize S3_PREFIX like config.normalize_rel_path:
# convert '\' -> '/', trim whitespace and outer '/', collapse '//', reject '.' or '..'
raw_prefix=$(trim_str "${S3_PREFIX:-}")
raw_prefix="${raw_prefix//\\//}"
while [[ "$raw_prefix" == /* ]]; do raw_prefix="${raw_prefix#/}"; done
while [[ "$raw_prefix" == */ ]]; do raw_prefix="${raw_prefix%/}"; done
while [[ "$raw_prefix" == *"//"* ]]; do raw_prefix="${raw_prefix//\/\///}"; done

if [[ -z "$raw_prefix" ]]; then
    log_msg ERROR "Missing or empty S3_PREFIX in '$ENV_FILE'; refusing to target bucket root."
    exit 10
fi

IFS='/' read -r -a _prefix_segs <<< "$raw_prefix"
for seg in "${_prefix_segs[@]}"; do
    if [[ "$seg" == "." || "$seg" == ".." || -z "$seg" ]]; then
        log_msg ERROR "Invalid segment '$seg' in S3_PREFIX='$S3_PREFIX'."
        exit 10
    fi
done
S3_PREFIX="$raw_prefix"

S3_REGION=$(trim_str "${S3_REGION:-${AWS_REGION:-${AWS_DEFAULT_REGION:-ap-south-1}}}")
[[ -z "$S3_REGION" ]] && S3_REGION="ap-south-1"
S3_PROVIDER=$(trim_str "${S3_PROVIDER:-AWS}")
[[ -z "$S3_PROVIDER" ]] && S3_PROVIDER="AWS"
S3_ENDPOINT=$(trim_str "${S3_ENDPOINT:-}")
EC2_METADATA_DISABLED=$(trim_str "${EC2_METADATA_DISABLED:-true}")

RCLONE_BIN=$(trim_str "${RCLONE_BINARY:-rclone}")
if [[ "$RCLONE_BIN" == */* ]]; then
    if [[ ! -x "$RCLONE_BIN" ]]; then
        log_msg ERROR "Configured RCLONE_BINARY '$RCLONE_BIN' is not executable."
        exit 12
    fi
elif ! command -v "$RCLONE_BIN" >/dev/null 2>&1; then
    log_msg ERROR "rclone binary '$RCLONE_BIN' not found in PATH."
    exit 12
fi

# =============================================================================
# Configure Ephemeral rclone Environment (mirrors log_sync.runner)
# =============================================================================
export XDG_CACHE_HOME="${XDG_CACHE_HOME:-/tmp/rclone-cache}"
export XDG_CONFIG_HOME="${XDG_CONFIG_HOME:-/tmp/rclone-config}"
export RCLONE_TEMP_DIR="${RCLONE_TEMP_DIR:-/tmp}"

if [[ "${EC2_METADATA_DISABLED,,}" == "true" || "$EC2_METADATA_DISABLED" == "1" ]]; then
    export AWS_EC2_METADATA_DISABLED="true"
fi

if [[ -z "${AWS_ACCESS_KEY_ID:-}" || -z "${AWS_SECRET_ACCESS_KEY:-}" ]]; then
    export AWS_SDK_LOAD_CONFIG="${AWS_SDK_LOAD_CONFIG:-true}"
    # If root cron runs without static keys, fall back to the .env owner's ~/.aws if present
    if (( EUID == 0 )) && [[ ! -d /root/.aws ]] && [[ -z "${AWS_SHARED_CREDENTIALS_FILE:-}" ]]; then
        env_uid=$(stat -c '%u' "$ENV_FILE" 2>/dev/null || true)
        if [[ "$env_uid" =~ ^[0-9]+$ ]]; then
            owner_home=$(getent passwd "$env_uid" | awk -F: 'NR==1 {print $6}')
            if [[ -n "$owner_home" && -d "${owner_home}/.aws" ]]; then
                [[ -f "${owner_home}/.aws/credentials" ]] && export AWS_SHARED_CREDENTIALS_FILE="${owner_home}/.aws/credentials"
                [[ -f "${owner_home}/.aws/config" ]] && export AWS_CONFIG_FILE="${owner_home}/.aws/config"
            fi
        fi
    fi
fi

export RCLONE_CONFIG_DST_TYPE="s3"
export RCLONE_CONFIG_DST_PROVIDER="$S3_PROVIDER"
export RCLONE_CONFIG_DST_ENV_AUTH="true"
export RCLONE_CONFIG_DST_REGION="$S3_REGION"
export RCLONE_CONFIG_DST_NO_CHECK_BUCKET="true"
if [[ -n "$S3_ENDPOINT" ]]; then
    export RCLONE_CONFIG_DST_ENDPOINT="$S3_ENDPOINT"
    export RCLONE_CONFIG_DST_FORCE_PATH_STYLE="true"
fi

# =============================================================================
# Execute Recursive S3 Delete Across <bucket>/<prefix>/<plant>/<bay>/<side>/<machine>/...
# =============================================================================
TARGET_URI="dst:${S3_BUCKET}/${S3_PREFIX}"

rclone_args=(
    delete
    "$TARGET_URI"
    --config /dev/null
    --min-age "$MIN_AGE"
    --fast-list
    --checkers "$CHECKERS"
    --transfers "$TRANSFERS"
    --contimeout "${CONTIMEOUT_SEC}s"
    --timeout "${IDLE_TIMEOUT_SEC}s"
    --retries 2
    --low-level-retries 3
    --stats 0
    --log-level INFO
)

if [[ "$USE_MTIME" != "1" ]]; then
    rclone_args+=(--use-server-modtime)
fi
if [[ "$DRY_RUN" == "1" ]]; then
    rclone_args+=(--dry-run)
fi

log_msg INFO "Starting S3 cleanup on s3://${S3_BUCKET}/${S3_PREFIX}/ (min_age=${MIN_AGE}, use_mtime=${USE_MTIME}, dry_run=${DRY_RUN})"

tmp_out=$(mktemp "${STATE_DIR}/rclone-delete.XXXXXX")
trap 'rm -f "$tmp_out"' EXIT

set +e
"$RCLONE_BIN" "${rclone_args[@]}" >"$tmp_out" 2>&1
rc=$?
set -e

while IFS= read -r rline || [[ -n "$rline" ]]; do
    [[ -z "$rline" ]] && continue
    log_msg INFO "rclone: $rline"
done < "$tmp_out"

if (( rc == 0 )); then
    log_msg INFO "Completed S3 cleanup on s3://${S3_BUCKET}/${S3_PREFIX}/"
    exit 0
elif (( rc == 3 )); then
    log_msg INFO "S3 prefix s3://${S3_BUCKET}/${S3_PREFIX}/ has no objects yet (rclone exit 3); nothing to delete."
    exit 0
else
    log_msg ERROR "S3 cleanup failed on s3://${S3_BUCKET}/${S3_PREFIX}/ with rclone exit code ${rc}."
    exit "$rc"
fi
