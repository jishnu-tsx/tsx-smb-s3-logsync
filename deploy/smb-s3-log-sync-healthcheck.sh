#!/usr/bin/env bash
set -euo pipefail

# =============================================================================
# Configurable Settings (verify these 4 against your server before enabling)
# =============================================================================
APP_DIR="${APP_DIR:-/opt/smb-s3-log-sync}"          # Host deploy root (parent of ./config and ./logs)
PODMAN_USER="${PODMAN_USER:-logsync}"               # Rootless Podman Linux user; set "" for rootful Podman
CONTAINER_NAME="${CONTAINER_NAME:-smb-s3-log-sync}" # Exact `podman ps` container name
SERVICE_NAME="${SERVICE_NAME:-smb-s3-log-sync.service}" # Exact systemd unit name (user unit when PODMAN_USER is set)
MANAGEMENT_MODE="${MANAGEMENT_MODE:-systemd}"       # "systemd" (recommended Quadlet) or "standalone"

# Paths (defaults support root cron/sudo execution and non-root manual/test runs)
HEARTBEAT_FILE="${HEARTBEAT_FILE:-${APP_DIR}/logs/heartbeat.log}"
if [[ -z "${STATE_DIR:-}" ]]; then
    if (( EUID == 0 )); then
        STATE_DIR="/run/smb-s3-log-sync-healthcheck"
    else
        STATE_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}/smb-s3-log-sync-healthcheck"
    fi
fi
HEALTHCHECK_LOG="${HEALTHCHECK_LOG:-$([[ $EUID -eq 0 ]] && echo /var/log/smb-s3-log-sync-healthcheck.log || echo "${STATE_DIR}/healthcheck.log")}"

# Thresholds & Guardrails
MAX_FAILS="${MAX_FAILS:-3}"                         # Consecutive failed checks before recovery
MAX_HEARTBEAT_AGE_SEC="${MAX_HEARTBEAT_AGE_SEC:-45}" # Max allowed age of heartbeat ts (main.py writes every 10s)
START_GRACE_SEC="${START_GRACE_SEC:-60}"            # Skip checks for newly started containers
MAX_RESTARTS_PER_WINDOW="${MAX_RESTARTS_PER_WINDOW:-3}" # Hard cap on healthcheck-triggered restarts
RESTART_WINDOW_SEC="${RESTART_WINDOW_SEC:-3600}"    # Sliding window for restart cap (1 hour)
CMD_TIMEOUT_SEC="${CMD_TIMEOUT_SEC:-10}"            # Prevent podman/systemctl calls from hanging

# =============================================================================
# Internals
# =============================================================================
FAIL_COUNT_FILE="${STATE_DIR}/fail_count"
RESTARTS_FILE="${STATE_DIR}/restarts.log"
LOCK_FILE="${STATE_DIR}/cron.lock"
LOG_TAG="smb-s3-log-sync-healthcheck"

mkdir -p "$STATE_DIR"
chmod 0700 "$STATE_DIR"

log_msg() {
    local level=$1
    shift
    local ts
    ts=$(date -u '+%Y-%m-%dT%H:%M:%SZ')
    printf '%s [%s] %s\n' "$ts" "$level" "$*" >> "$HEALTHCHECK_LOG"
    if command -v logger >/dev/null 2>&1; then
        case "$level" in
            CRITICAL) logger -t "$LOG_TAG" -p daemon.crit -- "$*" ;;
            ERROR)    logger -t "$LOG_TAG" -p daemon.err -- "$*" ;;
            WARN)     logger -t "$LOG_TAG" -p daemon.warning -- "$*" ;;
            *)        logger -t "$LOG_TAG" -p daemon.info -- "$*" ;;
        esac
    fi
}

reset_fails() {
    printf '0\n' > "$FAIL_COUNT_FILE"
}

read_fails() {
    local val="0"
    if [[ -r "$FAIL_COUNT_FILE" ]]; then
        IFS= read -r val < "$FAIL_COUNT_FILE" || val="0"
    fi
    if [[ ! $val =~ ^[0-9]+$ ]]; then
        val=0
    fi
    printf '%s' "$val"
}

# Prevent overlapping cron runs
exec 9>"$LOCK_FILE"
if ! flock -n 9; then
    log_msg WARN "Previous healthcheck run still holding lock; skipping this tick."
    exit 0
fi

PODMAN_UID=""
if (( EUID == 0 )) && [[ -n "$PODMAN_USER" ]]; then
    PODMAN_UID=$(id -u "$PODMAN_USER" 2>/dev/null || true)
    if [[ ! $PODMAN_UID =~ ^[0-9]+$ ]]; then
        log_msg ERROR "PODMAN_USER='$PODMAN_USER' does not exist on this host."
        exit 1
    fi
fi

run_as_podman_user() {
    if (( EUID == 0 )) && [[ -n "$PODMAN_USER" ]]; then
        timeout "$CMD_TIMEOUT_SEC" runuser -u "$PODMAN_USER" -- \
            env PATH="$PATH" \
            XDG_RUNTIME_DIR="/run/user/${PODMAN_UID}" \
            DBUS_SESSION_BUS_ADDRESS="unix:path=/run/user/${PODMAN_UID}/bus" \
            "$@"
    else
        timeout "$CMD_TIMEOUT_SEC" "$@"
    fi
}

run_systemctl_active() {
    if [[ -n "$PODMAN_USER" ]]; then
        run_as_podman_user systemctl --user is-active "$SERVICE_NAME" 2>/dev/null || true
    else
        timeout "$CMD_TIMEOUT_SEC" systemctl is-active "$SERVICE_NAME" 2>/dev/null || true
    fi
}

# 1. Lifecycle Gate: never interfere with stopped, booting, or fatally-exited (10/11/12/20) service
if [[ "$MANAGEMENT_MODE" == "systemd" ]]; then
    svc_state=$(run_systemctl_active)
    if [[ "$svc_state" != "active" ]]; then
        reset_fails
        exit 0
    fi
elif [[ "$MANAGEMENT_MODE" != "standalone" ]]; then
    log_msg ERROR "Invalid MANAGEMENT_MODE='$MANAGEMENT_MODE' (expected 'systemd' or 'standalone')."
    exit 1
fi

container_status=$(run_as_podman_user podman inspect --format '{{.State.Status}}' "$CONTAINER_NAME" 2>/dev/null || printf 'missing')
if [[ "$container_status" != "running" && "$container_status" != "paused" ]]; then
    reset_fails
    exit 0
fi

# 2. Startup Grace Period (using kernel mtime of container PID 1 in /proc)
now_epoch=$(date +%s)
init_pid=$(run_as_podman_user podman inspect --format '{{.State.Pid}}' "$CONTAINER_NAME" 2>/dev/null || printf '0')
if [[ ! $init_pid =~ ^[1-9][0-9]*$ ]] || [[ ! -d "/proc/${init_pid}" ]]; then
    log_msg WARN "Container '$CONTAINER_NAME' has invalid PID '$init_pid'; skipping check."
    exit 0
fi

container_start_epoch=$(stat -c %Y "/proc/${init_pid}" 2>/dev/null || printf '0')
if [[ ! $container_start_epoch =~ ^[0-9]+$ ]]; then
    container_start_epoch=0
fi

if (( container_start_epoch > 0 && (now_epoch - container_start_epoch) < START_GRACE_SEC )); then
    reset_fails
    exit 0
fi

# 3. Evaluate Health Checks
reasons=()
if [[ "$container_status" == "paused" ]]; then
    reasons+=("container_paused")
fi

# 3a. Parse and validate heartbeat.log (strict non-sourcing KEY=VALUE parser)
if [[ ! -r "$HEARTBEAT_FILE" ]]; then
    reasons+=("heartbeat_missing:${HEARTBEAT_FILE}")
else
    hb_ts=""
    hb_overdue=""
    hb_audit_ok=""
    while IFS='=' read -r key val || [[ -n "$key" ]]; do
        val=${val%$'\r'}
        case "$key" in
            ts)         hb_ts=$val ;;
            overdue_at) hb_overdue=$val ;;
            audit_ok)   hb_audit_ok=$val ;;
        esac
    done < "$HEARTBEAT_FILE"

    if [[ ! $hb_ts =~ ^[0-9]+$ || ! $hb_overdue =~ ^[0-9]+$ || ! $hb_audit_ok =~ ^[01]$ ]]; then
        reasons+=("heartbeat_malformed")
    else
        if (( container_start_epoch > 0 && hb_ts < (container_start_epoch - 5) )); then
            reasons+=("heartbeat_from_prior_run:ts=${hb_ts}<start=${container_start_epoch}")
        elif (( (now_epoch - hb_ts) > MAX_HEARTBEAT_AGE_SEC )); then
            reasons+=("heartbeat_stale:age=$((now_epoch - hb_ts))s>max=${MAX_HEARTBEAT_AGE_SEC}s")
        fi

        if (( hb_overdue > 0 && now_epoch > hb_overdue )); then
            reasons+=("worker_overdue:overdue_by=$((now_epoch - hb_overdue))s")
        fi

        if (( hb_audit_ok != 1 )); then
            reasons+=("audit_log_write_failed")
        fi
    fi
fi

# 3b. Detect zombie ('Z') rclone processes inside container via cgroup v2 /proc (fallback: podman top)
zombie_rclone=0
cg_rel=""
if [[ -r "/proc/${init_pid}/cgroup" ]]; then
    while IFS=: read -r _ _ path; do
        cg_rel="$path"
    done < "/proc/${init_pid}/cgroup"
fi

cg_procs="/sys/fs/cgroup${cg_rel}/cgroup.procs"
if [[ -n "$cg_rel" && -r "$cg_procs" ]]; then
    while IFS= read -r p; do
        [[ $p =~ ^[0-9]+$ ]] || continue
        comm=$(cat "/proc/${p}/comm" 2>/dev/null || true)
        [[ "$comm" == "rclone" ]] || continue
        stat_line=$(cat "/proc/${p}/stat" 2>/dev/null || true)
        [[ -n "$stat_line" ]] || continue
        rest="${stat_line##*) }"
        pstate="${rest%% *}"
        if [[ "$pstate" == "Z" ]]; then
            zombie_rclone=$((zombie_rclone + 1))
        fi
    done < "$cg_procs"
else
    while IFS= read -r line; do
        if [[ $line =~ ^Z[[:space:]]+rclone$ ]]; then
            zombie_rclone=$((zombie_rclone + 1))
        fi
    done < <(run_as_podman_user podman top "$CONTAINER_NAME" state comm 2>/dev/null || true)
fi

if (( zombie_rclone > 0 )); then
    reasons+=("zombie_rclone_count=${zombie_rclone}")
fi

# 4. Healthy Path
if (( ${#reasons[@]} == 0 )); then
    prev_fails=$(read_fails)
    if (( prev_fails > 0 )); then
        log_msg INFO "Container '$CONTAINER_NAME' recovered (clearing ${prev_fails} prior failure(s))."
    fi
    reset_fails
    exit 0
fi

# 5. Unhealthy Path: Track Consecutive Failures
reason_str=$(IFS=';'; printf '%s' "${reasons[*]}")
fails=$(read_fails)
fails=$((fails + 1))
printf '%s\n' "$fails" > "$FAIL_COUNT_FILE"

if (( fails < MAX_FAILS )); then
    log_msg WARN "Unhealthy (${fails}/${MAX_FAILS}): ${reason_str}"
    exit 0
fi

# 6. Sliding-Window Restart Cap
cutoff=$((now_epoch - RESTART_WINDOW_SEC))
recent_restarts=()
if [[ -r "$RESTARTS_FILE" ]]; then
    while IFS= read -r rts; do
        if [[ $rts =~ ^[0-9]+$ ]] && (( rts >= cutoff )); then
            recent_restarts+=("$rts")
        fi
    done < "$RESTARTS_FILE"
fi

if (( ${#recent_restarts[@]} >= MAX_RESTARTS_PER_WINDOW )); then
    log_msg CRITICAL "Unhealthy (${fails}/${MAX_FAILS}: ${reason_str}), but restart cap reached (${#recent_restarts[@]}/${MAX_RESTARTS_PER_WINDOW} in ${RESTART_WINDOW_SEC}s). Manual intervention required."
    exit 0
fi

# 7. Execute Recovery
recent_restarts+=("$now_epoch")
printf '%s\n' "${recent_restarts[@]}" > "${RESTARTS_FILE}.tmp"
mv -f "${RESTARTS_FILE}.tmp" "$RESTARTS_FILE"
reset_fails

log_msg ERROR "Threshold reached (${fails}/${MAX_FAILS}: ${reason_str}). Triggering recovery via podman kill (${MANAGEMENT_MODE} mode)."

if run_as_podman_user podman kill "$CONTAINER_NAME" >/dev/null 2>&1; then
    if [[ "$MANAGEMENT_MODE" == "standalone" ]]; then
        if run_as_podman_user podman start "$CONTAINER_NAME" >/dev/null 2>&1; then
            log_msg INFO "Standalone container '$CONTAINER_NAME' restarted successfully."
        else
            log_msg CRITICAL "Killed '$CONTAINER_NAME' but 'podman start' failed."
        fi
    else
        log_msg INFO "Killed '$CONTAINER_NAME'; systemd '${SERVICE_NAME}' will restart it via Restart=on-failure."
    fi
else
    log_msg CRITICAL "Failed to execute 'podman kill ${CONTAINER_NAME}'."
fi
