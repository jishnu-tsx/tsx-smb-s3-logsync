#!/usr/bin/env bash
set -euo pipefail

# =============================================================================
# Configurable Settings (verify these against your server before enabling)
# =============================================================================
APP_DIR="${APP_DIR:-/home/4515283/smb-s3-poller/smb-s3-log-sync}"   # Deploy root (parent of ./config and ./logs)
SERVICE_NAME="${SERVICE_NAME:-smb-s3-log-sync.service}"   # Exact systemd unit name
SYSTEMCTL_SCOPE="${SYSTEMCTL_SCOPE:-system}"              # "system" (/etc/systemd/system) or "user"
SERVICE_USER="${SERVICE_USER:-}"                          # Only used when SYSTEMCTL_SCOPE="user" (supports numeric usernames like 4515283)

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
MAX_FAILS="${MAX_FAILS:-3}"                               # Consecutive failed checks before recovery
MAX_HEARTBEAT_AGE_SEC="${MAX_HEARTBEAT_AGE_SEC:-45}"       # Max allowed age of heartbeat ts (main.py writes every 10s)
START_GRACE_SEC="${START_GRACE_SEC:-60}"                  # Skip checks for newly started service
MAX_RESTARTS_PER_WINDOW="${MAX_RESTARTS_PER_WINDOW:-6}"   # Hard cap on healthcheck-triggered restarts
RESTART_WINDOW_SEC="${RESTART_WINDOW_SEC:-3600}"          # Sliding window for restart cap (1 hour)
CMD_TIMEOUT_SEC="${CMD_TIMEOUT_SEC:-10}"                  # Prevent systemctl calls from hanging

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

# Resolve numeric UID unambiguously even if SERVICE_USER is all digits (e.g. "4515283")
SERVICE_UID=""
if [[ "$SYSTEMCTL_SCOPE" == "user" ]]; then
    if (( EUID == 0 )); then
        if [[ -z "$SERVICE_USER" ]]; then
            log_msg ERROR "SERVICE_USER must be set when SYSTEMCTL_SCOPE='user' and running as root."
            exit 1
        fi
        SERVICE_UID=$(getent passwd "$SERVICE_USER" | awk -F: -v u="$SERVICE_USER" '$1 == u {print $3; exit}')
        if [[ ! $SERVICE_UID =~ ^[0-9]+$ ]]; then
            log_msg ERROR "SERVICE_USER='$SERVICE_USER' not found in passwd database."
            exit 1
        fi
    fi
elif [[ "$SYSTEMCTL_SCOPE" != "system" ]]; then
    log_msg ERROR "Invalid SYSTEMCTL_SCOPE='$SYSTEMCTL_SCOPE' (expected 'system' or 'user')."
    exit 1
fi

run_systemctl() {
    if [[ "$SYSTEMCTL_SCOPE" == "user" ]]; then
        if (( EUID == 0 )); then
            timeout "$CMD_TIMEOUT_SEC" runuser -u "$SERVICE_USER" -- \
                env PATH="$PATH" \
                XDG_RUNTIME_DIR="/run/user/${SERVICE_UID}" \
                DBUS_SESSION_BUS_ADDRESS="unix:path=/run/user/${SERVICE_UID}/bus" \
                systemctl --user "$@"
        else
            timeout "$CMD_TIMEOUT_SEC" systemctl --user "$@"
        fi
    else
        timeout "$CMD_TIMEOUT_SEC" systemctl "$@"
    fi
}

# 1. Lifecycle Gate: never interfere with stopped, restarting, or fatally-exited (10/11/12/20) service
svc_state=$(run_systemctl is-active "$SERVICE_NAME" 2>/dev/null || true)
if [[ "$svc_state" != "active" ]]; then
    reset_fails
    exit 0
fi

# 2. Main PID & Startup Grace Period (using kernel mtime of MainPID in /proc)
now_epoch=$(date +%s)
main_pid=$(run_systemctl show -p MainPID --value "$SERVICE_NAME" 2>/dev/null || printf '0')
if [[ ! $main_pid =~ ^[1-9][0-9]*$ ]] || [[ ! -d "/proc/${main_pid}" ]]; then
    log_msg WARN "Service '$SERVICE_NAME' has invalid MainPID '$main_pid'; skipping check."
    exit 0
fi

proc_start_epoch=$(stat -c %Y "/proc/${main_pid}" 2>/dev/null || printf '0')
if [[ ! $proc_start_epoch =~ ^[0-9]+$ ]]; then
    proc_start_epoch=0
fi

if (( proc_start_epoch > 0 && (now_epoch - proc_start_epoch) < START_GRACE_SEC )); then
    reset_fails
    exit 0
fi

# 3. Evaluate Health Checks
reasons=()

# Detect stopped main process (e.g. SIGSTOP / T state)
if [[ -r "/proc/${main_pid}/stat" ]]; then
    main_stat=$(cat "/proc/${main_pid}/stat" 2>/dev/null || true)
    if [[ -n "$main_stat" ]]; then
        main_rest="${main_stat##*) }"
        main_pstate="${main_rest%% *}"
        if [[ "$main_pstate" == "T" || "$main_pstate" == "t" ]]; then
            reasons+=("main_process_stopped")
        fi
    fi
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
        if (( proc_start_epoch > 0 && hb_ts < (proc_start_epoch - 5) )); then
            reasons+=("heartbeat_from_prior_run:ts=${hb_ts}<start=${proc_start_epoch}")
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

# 3b. Detect zombie ('Z') rclone processes in the service cgroup via /proc (fallback: ps)
zombie_rclone=0
cg_rel=""
if [[ -r "/proc/${main_pid}/cgroup" ]]; then
    while IFS=: read -r _ _ path; do
        cg_rel="$path"
    done < "/proc/${main_pid}/cgroup"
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
    while read -r ppid pstate pcomm; do
        if [[ "$ppid" == "$main_pid" && "$pstate" == "Z" && "$pcomm" == "rclone" ]]; then
            zombie_rclone=$((zombie_rclone + 1))
        fi
    done < <(timeout "$CMD_TIMEOUT_SEC" ps -eo ppid=,state=,comm= 2>/dev/null || true)
fi

if (( zombie_rclone > 0 )); then
    reasons+=("zombie_rclone_count=${zombie_rclone}")
fi

# 4. Healthy Path
if (( ${#reasons[@]} == 0 )); then
    prev_fails=$(read_fails)
    if (( prev_fails > 0 )); then
        log_msg INFO "Service '$SERVICE_NAME' recovered (clearing ${prev_fails} prior failure(s))."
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

# 7. Execute Recovery: SIGKILL entire service cgroup so systemd restarts cleanly via Restart=on-failure
recent_restarts+=("$now_epoch")
printf '%s\n' "${recent_restarts[@]}" > "${RESTARTS_FILE}.tmp"
mv -f "${RESTARTS_FILE}.tmp" "$RESTARTS_FILE"
reset_fails

log_msg ERROR "Threshold reached (${fails}/${MAX_FAILS}: ${reason_str}). Triggering recovery via systemctl kill (${SERVICE_NAME})."

if kill_out=$(run_systemctl kill --kill-who=all -s SIGKILL "$SERVICE_NAME" 2>&1); then
    log_msg INFO "Sent SIGKILL to '${SERVICE_NAME}' cgroup; systemd will restart it via Restart=on-failure."
else
    # Give systemd/kernel a moment to reap MainPID; systemd can kill MainPID and still
    # return EINVAL/ESRCH ("Failed to send signal SIGKILL to auxiliary processes") during cgroup teardown.
    sleep 1
    post_pid=$(run_systemctl show -p MainPID --value "$SERVICE_NAME" 2>/dev/null || true)
    post_state=$(run_systemctl is-active "$SERVICE_NAME" 2>/dev/null || true)
    if ! kill -0 "$main_pid" 2>/dev/null || [[ "$post_pid" != "$main_pid" ]] || [[ "$post_state" != "active" ]]; then
        log_msg INFO "Sent SIGKILL to '${SERVICE_NAME}' (PID ${main_pid} terminated; systemd note: ${kill_out})."
    elif kill_main_out=$(run_systemctl kill --kill-who=main -s SIGKILL "$SERVICE_NAME" 2>&1); then
        log_msg INFO "Sent SIGKILL to '${SERVICE_NAME}' main PID ${main_pid} via fallback (all-kill note: ${kill_out})."
    else
        log_msg CRITICAL "Failed to execute 'systemctl kill -s SIGKILL ${SERVICE_NAME}': all='${kill_out}' main='${kill_main_out}'."
    fi
fi
