SHELL := /bin/bash
.DEFAULT_GOAL := help

PYTHON ?= python3
VENV ?= .venv
VENV_PYTHON := $(VENV)/bin/python
VENV_PIP := $(VENV)/bin/pip
ENVINIT ?= bin/envinit

CONFIG ?= config/targets.yaml
ENV_FILE ?= .env
LOG_DIR ?= ./logs
LOCK_FILE ?= ./logs/.sync.lock
CLI_LOG ?= $(LOG_DIR)/cli.out

IMAGE ?= localhost/smb-s3-log-sync:latest
CONTAINER_NAME ?= smb-s3-log-sync
STOP_TIMEOUT ?= 15

# Provision for dry-run on run-cli and run-podman:
#   make run-cli DRY_RUN=1
#   make run-podman DRY_RUN=1
#   make run-cli ARGS="--dry-run --once"
DRY_RUN ?= 0
ONCE ?= 0
ARGS ?=
DETACH ?=
REBUILD ?= 0

TRUTHY := 1 true TRUE yes YES on ON

DRY_RUN_FLAG := $(if $(filter $(DRY_RUN),$(TRUTHY)),--dry-run,)
ONCE_FLAG := $(if $(filter $(ONCE),$(TRUTHY)),--once,)
RUN_FLAGS := $(strip $(DRY_RUN_FLAG) $(ONCE_FLAG) $(ARGS))
LIVE_FLAGS := $(strip $(ONCE_FLAG) $(ARGS))

CLI_DETACH := $(if $(DETACH),$(DETACH),0)
PODMAN_RUN_DETACH := $(if $(DETACH),$(DETACH),0)
PODMAN_RESTART_DETACH := $(if $(DETACH),$(DETACH),1)

COMMA := ,
# Map CONFIG (e.g. config/targets.yaml) into the container's /app/config mount
CONTAINER_CONFIG := /app/config/$(patsubst config/%,%,$(CONFIG))
AWS_MOUNT := $(if $(wildcard $(HOME)/.aws),-v "$(HOME)/.aws:/tmp/.aws:ro$(COMMA)z",)

.PHONY: help setup test build-podman run-cli run-podman stop stop-cli stop-podman restart-cli restart-podman

help:
	@echo "Targets:"
	@echo "  setup           Create $(VENV) and install package + dev dependencies (editable)"
	@echo "  test            Run pytest suite in $(VENV)"
	@echo "  build-podman    Build the Podman image ($(IMAGE)) from Containerfile"
	@echo "  run-cli         Run log_sync locally via $(VENV)"
	@echo "  run-podman      Run log_sync in Podman (auto-builds image if missing)"
	@echo "  stop            Force-kill and remove the Podman container ($(CONTAINER_NAME)) if running"
	@echo "  stop-cli        Gracefully stop a running CLI instance (SIGTERM via lock file PID)"
	@echo "  stop-podman     Gracefully stop and remove the Podman container ($(CONTAINER_NAME))"
	@echo "  restart-cli     Cleanly stop running CLI instance and start live (no dry-run)"
	@echo "  restart-podman  Cleanly stop/remove container and start live in Podman (no dry-run)"
	@echo ""
	@echo "Flags / Variables (truthy values: 1, true, yes, on):"
	@echo "  DRY_RUN=1       Appends --dry-run to log_sync (passes --dry-run to rclone copy; no"
	@echo "                  files uploaded, post-process skipped, missing AWS creds allowed)."
	@echo "                  Allowed on: run-cli, run-podman. Forbidden on: restart-*."
	@echo "  ONCE=1          Appends --once to log_sync (execute one polling cycle per target,"
	@echo "                  then exit instead of running as a 24x7 loop)."
	@echo "  DETACH=1|0      Run in background (1) or foreground (0)."
	@echo "                  Defaults: 0 for run-cli, restart-cli, run-podman;"
	@echo "                            1 for restart-podman (uses podman -d)."
	@echo "                  When DETACH=1 on CLI, stdout/stderr go to CLI_LOG ($(CLI_LOG))."
	@echo "  REBUILD=1       Force Podman image rebuild before starting (run-podman, restart-podman)."
	@echo "  ARGS=\"...\"      Extra CLI flags forwarded to log_sync.main (e.g. \"--validate-only\","
	@echo "                  \"--max-age-override 72h\", or \"--dry-run --once\" on run-*)."
	@echo ""
	@echo "Path & Runtime Overrides:"
	@echo "  CONFIG=$(CONFIG)   YAML config file"
	@echo "  ENV_FILE=$(ENV_FILE)                 Env file passed to CLI / Podman"
	@echo "  LOG_DIR=$(LOG_DIR)               Host log directory (mounted to /app/logs)"
	@echo "  LOCK_FILE=$(LOCK_FILE)   Fallback lock file path if not set in ENV_FILE"
	@echo "  CLI_LOG=$(CLI_LOG)       Output log file when running CLI with DETACH=1"
	@echo "  STOP_TIMEOUT=$(STOP_TIMEOUT)              Seconds to wait for graceful SIGTERM shutdown"
	@echo "  IMAGE=$(IMAGE)"
	@echo "  CONTAINER_NAME=$(CONTAINER_NAME)"
	@echo "  PYTHON=$(PYTHON) / VENV=$(VENV)"
	@echo "  ENVINIT=$(ENVINIT)"
	@echo ""
	@echo "Examples:"
	@echo "  make setup"
	@echo "  make run-cli DRY_RUN=1 ONCE=1"
	@echo "  make run-podman DRY_RUN=1 ONCE=1"
	@echo "  make run-cli ARGS=\"--validate-only\""
	@echo "  make run-cli ARGS=\"--once --max-age-override 72h\""
	@echo "  make restart-cli DETACH=1"
	@echo "  make restart-podman REBUILD=1"
	@echo ""
	@echo "Note: GNU Make reserves '--dry-run' as its own CLI flag (-n)."
	@echo "Pass DRY_RUN=1 or ARGS=\"--dry-run\" to run-cli / run-podman instead."

setup:
	@mkdir -p "$(LOG_DIR)"
	@if [ ! -x "$(VENV_PYTHON)" ]; then \
		echo "Creating virtualenv at $(VENV)..."; \
		"$(PYTHON)" -m venv "$(VENV)"; \
	fi
	@echo "Installing smb-s3-log-sync (editable + dev) into $(VENV)..."
	@"$(VENV_PIP)" install -e ".[dev]"
	@if [ ! -f "$(ENV_FILE)" ]; then \
		echo "NOTE: $(ENV_FILE) not found. Copy .env.example to $(ENV_FILE) before running."; \
	fi
	@if [ ! -f "$(CONFIG)" ]; then \
		echo "NOTE: $(CONFIG) not found. Copy config/targets.example.yaml to $(CONFIG) before running."; \
	fi

test:
	@test -x "$(VENV_PYTHON)" || { echo "ERROR: $(VENV) not set up. Run 'make setup' first." >&2; exit 1; }
	@"$(VENV_PYTHON)" -m pytest

build-podman:
	@podman build -f Containerfile -t "$(IMAGE)" .

define check_cli_prereqs
	@test -x "$(VENV_PYTHON)" || { echo "ERROR: $(VENV) not set up. Run 'make setup' first." >&2; exit 1; }
	@test -x "$(ENVINIT)" || { echo "ERROR: envinit binary not found or not executable: $(ENVINIT)" >&2; exit 1; }
	@test -f "$(CONFIG)" || { echo "ERROR: Config file not found: $(CONFIG)" >&2; exit 1; }
	@test -f "$(ENV_FILE)" || { echo "ERROR: Env file not found: $(ENV_FILE)" >&2; exit 1; }
	@mkdir -p "$(LOG_DIR)"
endef

define check_podman_prereqs
	@command -v podman >/dev/null 2>&1 || { echo "ERROR: podman not found in PATH." >&2; exit 1; }
	@test -f "$(CONFIG)" || { echo "ERROR: Config file not found: $(CONFIG)" >&2; exit 1; }
	@test -f "$(ENV_FILE)" || { echo "ERROR: Env file not found: $(ENV_FILE)" >&2; exit 1; }
	@mkdir -p "$(LOG_DIR)"
endef

define forbid_dry_run
	@case " $(ARGS) " in \
		*" --dry-run "*|*" --dry-run="*) \
			echo "ERROR: --dry-run is not allowed for restart targets." >&2; \
			exit 2 ;; \
	esac
	@if [ -n "$(filter $(DRY_RUN),$(TRUTHY))" ]; then \
		echo "ERROR: DRY_RUN is not allowed for restart targets." >&2; \
		exit 2; \
	fi
endef

define launch_cli
	@if [ -n "$(filter $(1),$(TRUTHY))" ]; then \
		echo "Starting CLI daemon in background (logs: $(CLI_LOG))..."; \
		nohup "$(ENVINIT)" --env-file "$(ENV_FILE)" "$(VENV_PYTHON)" -m log_sync.main --config "$(CONFIG)" $(2) >> "$(CLI_LOG)" 2>&1 </dev/null & \
		echo "Started CLI PID $$!"; \
	else \
		exec "$(ENVINIT)" --env-file "$(ENV_FILE)" "$(VENV_PYTHON)" -m log_sync.main --config "$(CONFIG)" $(2); \
	fi
endef

define launch_podman
	@if [ -n "$(filter $(REBUILD),$(TRUTHY))" ] || ! podman image exists "$(IMAGE)"; then \
		$(MAKE) --no-print-directory build-podman IMAGE="$(IMAGE)"; \
	fi
	@if podman container exists "$(CONTAINER_NAME)"; then \
		running=$$(podman inspect -f '{{.State.Running}}' "$(CONTAINER_NAME)" 2>/dev/null || echo false); \
		if [ "$$running" = "true" ]; then \
			echo "ERROR: Container '$(CONTAINER_NAME)' is already running. Use 'make restart-podman' or 'make stop-podman'." >&2; \
			exit 1; \
		fi; \
		podman rm "$(CONTAINER_NAME)" >/dev/null; \
	fi
	@if [ -n "$(filter $(1),$(TRUTHY))" ]; then \
		podman run -d --name "$(CONTAINER_NAME)" \
			--env-file "$(ENV_FILE)" \
			--userns=keep-id:uid=1000,gid=1000 \
			--read-only --tmpfs /tmp:rw,noexec,nosuid,size=64m \
			--cap-drop=ALL --security-opt=no-new-privileges:true \
			-v "$(CURDIR)/config:/app/config:ro,z" \
			-v "$(abspath $(LOG_DIR)):/app/logs:rw,z" \
			$(AWS_MOUNT) \
			--stop-signal=SIGTERM --stop-timeout="$(STOP_TIMEOUT)" \
			"$(IMAGE)" \
			--config "$(CONTAINER_CONFIG)" $(2); \
		echo "Started '$(CONTAINER_NAME)'. Tail logs with: podman logs -f $(CONTAINER_NAME)"; \
	else \
		exec podman run --rm --name "$(CONTAINER_NAME)" \
			--env-file "$(ENV_FILE)" \
			--userns=keep-id:uid=1000,gid=1000 \
			--read-only --tmpfs /tmp:rw,noexec,nosuid,size=64m \
			--cap-drop=ALL --security-opt=no-new-privileges:true \
			-v "$(CURDIR)/config:/app/config:ro,z" \
			-v "$(abspath $(LOG_DIR)):/app/logs:rw,z" \
			$(AWS_MOUNT) \
			--stop-signal=SIGTERM --stop-timeout="$(STOP_TIMEOUT)" \
			"$(IMAGE)" \
			--config "$(CONTAINER_CONFIG)" $(2); \
	fi
endef

run-cli:
	$(call check_cli_prereqs)
	$(call launch_cli,$(CLI_DETACH),$(RUN_FLAGS))

define STOP_CLI_PY
import errno
import fcntl
import os
import signal
import sys
import time
from pathlib import Path
import dotenv

env_file = Path(sys.argv[1])
default_lock = sys.argv[2]
timeout = float(sys.argv[3])
env_vals = dotenv.dotenv_values(env_file) if env_file.is_file() else {}
lock_path = Path(env_vals.get("LOCK_FILE") or default_lock)

def try_probe_lock(path: Path):
    if not path.exists():
        return True, None
    fp = path.open("r+", encoding="utf-8")
    try:
        fcntl.flock(fp.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        fcntl.flock(fp.fileno(), fcntl.LOCK_UN)
        return True, None
    except OSError as exc:
        if exc.errno not in (errno.EAGAIN, errno.EACCES, errno.EWOULDBLOCK):
            raise
        fp.seek(0)
        raw = fp.read().strip()
        pid = int(raw) if raw.isdigit() else None
        return False, pid
    finally:
        fp.close()

free, pid = try_probe_lock(lock_path)
if free:
    print(f"No running CLI instance holding lock {lock_path}.")
    sys.exit(0)
if pid is None:
    print(f"ERROR: Lock {lock_path} is held, but PID could not be read.", file=sys.stderr)
    sys.exit(1)

print(f"Stopping CLI instance (PID {pid}) cleanly with SIGTERM...")
try:
    os.kill(pid, signal.SIGTERM)
except ProcessLookupError:
    pass

def is_pid_alive(target_pid: int) -> bool:
    try:
        os.kill(target_pid, 0)
    except ProcessLookupError:
        return False
    stat_path = Path(f"/proc/{target_pid}/stat")
    try:
        stat_text = stat_path.read_text(encoding="utf-8")
        rparen = stat_text.rfind(")")
        if rparen != -1:
            state = stat_text[rparen + 2 : rparen + 3]
            if state in ("Z", "X"):
                return False
    except OSError:
        pass
    return True

deadline = time.monotonic() + timeout
while time.monotonic() < deadline:
    alive = is_pid_alive(pid)
    free, _ = try_probe_lock(lock_path)
    if not alive and free:
        print(f"CLI instance (PID {pid}) stopped cleanly.")
        sys.exit(0)
    time.sleep(0.25)

print(f"ERROR: CLI instance (PID {pid}) did not exit within {timeout:.0f}s.", file=sys.stderr)
sys.exit(1)
endef
export STOP_CLI_PY

stop-cli:
	@test -x "$(VENV_PYTHON)" || { echo "ERROR: $(VENV) not set up. Run 'make setup' first." >&2; exit 1; }
	@"$(VENV_PYTHON)" -c "$$STOP_CLI_PY" "$(ENV_FILE)" "$(LOCK_FILE)" "$(STOP_TIMEOUT)"

restart-cli:
	$(call forbid_dry_run)
	$(call check_cli_prereqs)
	@$(MAKE) --no-print-directory stop-cli CONFIG="$(CONFIG)" ENV_FILE="$(ENV_FILE)" LOCK_FILE="$(LOCK_FILE)" STOP_TIMEOUT="$(STOP_TIMEOUT)"
	$(call launch_cli,$(CLI_DETACH),$(LIVE_FLAGS))

run-podman:
	$(call check_podman_prereqs)
	$(call launch_podman,$(PODMAN_RUN_DETACH),$(RUN_FLAGS))

stop:
	@command -v podman >/dev/null 2>&1 || { echo "ERROR: podman not found in PATH." >&2; exit 1; }
	@if podman container exists "$(CONTAINER_NAME)"; then \
		status=$$(podman inspect -f '{{.State.Status}}' "$(CONTAINER_NAME)" 2>/dev/null || echo unknown); \
		if [ "$$status" = "running" ] || [ "$$status" = "paused" ]; then \
			echo "Killing container '$(CONTAINER_NAME)' (status=$$status)..."; \
			podman kill "$(CONTAINER_NAME)" >/dev/null 2>&1 || true; \
		fi; \
		if podman container exists "$(CONTAINER_NAME)"; then \
			podman rm -f "$(CONTAINER_NAME)" >/dev/null; \
		fi; \
		echo "Container '$(CONTAINER_NAME)' killed and removed."; \
	else \
		echo "No container named '$(CONTAINER_NAME)' exists."; \
	fi

stop-podman:
	@command -v podman >/dev/null 2>&1 || { echo "ERROR: podman not found in PATH." >&2; exit 1; }
	@if podman container exists "$(CONTAINER_NAME)"; then \
		running=$$(podman inspect -f '{{.State.Running}}' "$(CONTAINER_NAME)" 2>/dev/null || echo false); \
		if [ "$$running" = "true" ]; then \
			echo "Stopping container '$(CONTAINER_NAME)' cleanly (timeout $(STOP_TIMEOUT)s)..."; \
			podman stop -t "$(STOP_TIMEOUT)" "$(CONTAINER_NAME)" >/dev/null; \
		fi; \
		if podman container exists "$(CONTAINER_NAME)"; then \
			podman rm "$(CONTAINER_NAME)" >/dev/null; \
		fi; \
		echo "Container '$(CONTAINER_NAME)' stopped and removed."; \
	else \
		echo "No container named '$(CONTAINER_NAME)' exists."; \
	fi

restart-podman:
	$(call forbid_dry_run)
	$(call check_podman_prereqs)
	@$(MAKE) --no-print-directory stop-podman CONTAINER_NAME="$(CONTAINER_NAME)" STOP_TIMEOUT="$(STOP_TIMEOUT)"
	$(call launch_podman,$(PODMAN_RESTART_DETACH),$(LIVE_FLAGS))
