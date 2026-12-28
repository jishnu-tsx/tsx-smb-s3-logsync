# Podman Production Verification Checklist (`smb-s3-log-sync`, Rootless Podman + Root Healthcheck)

Run this checklist end-to-end on the target Ubuntu/Linux host before enabling live 24x7 sync. Unless noted otherwise, commands assume the rootless service user `logsync` (built & run via `sudo -u logsync -H ...`), while the cron healthcheck runs as `root` (`PODMAN_USER=logsync`).

---

## 1. Pre-Flight: Rootless Image Build & Baked-Secret Hygiene

- [ ] **Ensure `logsync` exists with subuid/subgid ranges and linger enabled:**

  ```bash
  id logsync && grep '^logsync:' /etc/subuid /etc/subgid && loginctl show-user logsync -p Linger
  ```

  *Expected:* `Linger=yes` and `logsync:100000:65536` (or similar range) in both `/etc/subuid` and `/etc/subgid`.
- [ ] **Build the rootless image as `logsync` from the cleaned `Containerfile`** (no `awscli`, `yq`, or `post-process-s3.sh` inside):

  ```bash
  sudo -u logsync -H podman build -f Containerfile -t localhost/smb-s3-log-sync:latest .
  ```

- [ ] **Verify runtime user, read-only `/tmp` env, `rclone`, `envinit`, and timezone data:**

  ```bash
  sudo -u logsync -H podman run --rm --userns=keep-id:uid=1000,gid=1000 --entrypoint python localhost/smb-s3-log-sync:latest -c \
    "import os, subprocess; from zoneinfo import ZoneInfo; \
     assert os.getuid() == 1000; \
     assert os.environ['HOME'] == '/tmp'; \
     assert os.environ['XDG_CONFIG_HOME'] == '/tmp/rclone-config'; \
     print(subprocess.check_output(['rclone', '--version'], text=True).splitlines()[0]); \
     print('TZ:', ZoneInfo('Asia/Kolkata').key)"
  ```

  *Expected:* UID `1000`, `rclone v1.76.1`, `TZ: Asia/Kolkata`.
- [ ] **Verify no `.env` or `targets.yaml` is baked into the image:**

  ```bash
  sudo -u logsync -H podman run --rm --entrypoint python localhost/smb-s3-log-sync:latest -c \
    "import os; assert not os.path.exists('/app/.env') and not os.path.exists('/app/config/targets.yaml'); print('CLEAN')"
  ```

  *Expected:* `CLEAN`.

---

## 2. Host Directory Permissions & SELinux/Volume Prep

- [ ] **Create host directories owned by `logsync:logsync`** (`UserNS=keep-id:uid=1000,gid=1000` maps host `logsync` to container UID/GID `1000`):

  ```bash
  sudo mkdir -p /opt/smb-s3-log-sync/config /opt/smb-s3-log-sync/logs
  sudo chown -R logsync:logsync /opt/smb-s3-log-sync
  sudo chmod 0750 /opt/smb-s3-log-sync /opt/smb-s3-log-sync/config /opt/smb-s3-log-sync/logs
  sudo chmod 0600 /opt/smb-s3-log-sync/.env
  sudo chmod 0640 /opt/smb-s3-log-sync/config/targets.yaml
  ```

  *(Note: all manual `podman run` commands below MUST pass `--userns=keep-id:uid=1000,gid=1000` so bind-mounted files stay owned by `logsync`.)*

---

## 3. `envinit` Secret Obscuring & Fail-Fast Checks

`envinit` (`ENTRYPOINT` before `python`) reveals any env var matching `^[A-Za-z0-9_-]{8}\+[A-Za-z0-9_-]{23,}$` via `rclone reveal -- <suffix>` and passes plaintext in-memory via `execvp`.

- [ ] **Generate obscured values for `.env` (`S3_BUCKET`, `S3_PREFIX`, `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`):**

  ```bash
  SALT="k9x2m7Qa"  # use a fresh 8-char [A-Za-z0-9_-] salt per secret
  OBS=$(sudo -u logsync -H podman run --rm --entrypoint rclone localhost/smb-s3-log-sync:latest obscure "YOUR_SECRET_VALUE")
  echo "${SALT}+${OBS}"
  ```

- [ ] **Verify `envinit` fails fast on a malformed obscured value (must exit `1` before Python starts):**

  ```bash
  sudo -u logsync -H podman run --rm --userns=keep-id:uid=1000,gid=1000 \
    -e S3_BUCKET="badSalt1+AAAAAAAAAAAAAAAAAAAAAAAA" \
    localhost/smb-s3-log-sync:latest --config /app/config/targets.yaml --validate-only
  echo "exit=$?"
  ```

  *Expected:* `envinit: S3_BUCKET: ...` on stderr and `exit=1`.
- [ ] **Verify `envinit` reveals `.env` secrets cleanly on live `--validate-only`:**
  - Make sure `.env` does **not** rely on removed variables (`S3_DEST_PREFIX`, `S3_DEST_BUCKET`, `S3_DESTINATION_URI`, `POST_PROCESS_SCRIPT`, `POST_PROCESS_TIMEOUT_SEC`).

---

## 4. `targets.yaml` Schema & Pydantic Validation (`--validate-only`)

- [ ] **Confirm every target in `config/targets.yaml` has the mandatory fields:**
  - `plant_name` (non-empty string, no `/`, `\`, `.`, `..`, or control chars)
  - `bay_name` (non-empty string, no `/`, `\`, `.`, `..`, or control chars)
  - `side` (exact `"TOP"` or `"BOT"` — **not** `"BOTTOM"` or lowercase)
  - `password_obscured` (from `rclone obscure`)
  - No top-level `global:` or `s3:` blocks (those belong in `.env`)
  - Same `name` is allowed across different `(plant_name, bay_name, side)` combinations, but never duplicated within the same `(plant_name, bay_name, side)`.
- [ ] **Run `--validate-only` inside a hardened read-only rootless container (must exit `0`):**

  ```bash
  sudo -u logsync -H podman run --rm \
    --userns=keep-id:uid=1000,gid=1000 \
    --env-file /opt/smb-s3-log-sync/.env \
    --read-only --tmpfs /tmp:rw,noexec,nosuid,size=64m \
    --cap-drop=ALL --security-opt=no-new-privileges:true \
    -v /opt/smb-s3-log-sync/config:/app/config:ro,z \
    -v /opt/smb-s3-log-sync/logs:/app/logs:rw,z \
    localhost/smb-s3-log-sync:latest \
    --config /app/config/targets.yaml --validate-only
  echo "exit=$?"
  ```

  *Expected:* `exit=0`.
- [ ] **Negative validation check (must exit `10` = `EXIT_CONFIG_ERROR`):**
  - Temporarily test a copy with `side: BOTTOM` or missing `plant_name` / `bay_name` or `SYNC_MAX_AGE=0h` and verify `--validate-only` exits `10`.

---

## 5. `--dry-run --once`: S3 Layout, No IP Folder, Zero Pending `.txt`

- [ ] **Run a single hardened dry-run pass as `logsync`:**

  ```bash
  sudo -u logsync -H podman run --rm \
    --userns=keep-id:uid=1000,gid=1000 \
    --env-file /opt/smb-s3-log-sync/.env \
    --read-only --tmpfs /tmp:rw,noexec,nosuid,size=64m \
    --cap-drop=ALL --security-opt=no-new-privileges:true \
    -v /opt/smb-s3-log-sync/config:/app/config:ro,z \
    -v /opt/smb-s3-log-sync/logs:/app/logs:rw,z \
    localhost/smb-s3-log-sync:latest \
    --config /app/config/targets.yaml --dry-run --once
  echo "exit=$?"
  ```

  *(If using AWS profile files instead of env keys, mount `-v /opt/smb-s3-log-sync/aws:/tmp/.aws:ro,z`.)*
- [ ] **Verify startup banner & outputs:**
  - `INFO: log_sync started targets=[<plant>/<bay>/TOP/..., <plant>/<bay>/BOT/...] dry_run=True once=True s3_prefix=<S3_BUCKET>/<S3_PREFIX>`
  - `logs/pending/` was **not** written during `--dry-run`.
  - `logs/heartbeat.log` **was** created with `ts=...`, `overdue_at=0`, `audit_ok=1`, `active_workers=0`.
  - `logs/runs/YYYY-MM-DD.jsonl` and `logs/audit-YYYY-MM-DD.csv` recorded every target run (and at each 24-hour `TIMEZONE` midnight rollover, the previous day's CSV and JSONL files are zipped into `logs/audit-YYYY-MM-DD.zip` and fresh daily files are created).
- [ ] **Inspect `argv_redacted` inside `logs/runs/YYYY-MM-DD.jsonl`:**
  - Destination URI (`argv_redacted[3]`) is `dst:<S3_BUCKET>/<S3_PREFIX>/<plant_name>/<bay_name>/<side>/<target.name>/<smb_share>[/<smb_subpath>][/<date_subpath>]`.
  - **Confirm machine IP (`target.ip`) is NOT in the S3 destination path.**
  - Verb is `copy` (never `sync`, `move`, `delete`, `purge`), `--bwlimit` and `--low-level-retries 1` are present, `--dry-run` is present.
- [ ] **Confirm secret redaction across ALL log files:**
  - `grep` for your plaintext AWS keys, obscured SMB passwords, and raw S3 values inside `logs/audit-*.csv`, `logs/runs/*.jsonl`, and `logs/heartbeat.log` — **zero matches**.

---

## 6. Live `--once`: `pending/manifest.txt` Contract & Real S3 Paths

- [ ] **Run a single live pass (`--once` without `--dry-run`) as `logsync`:**

  ```bash
  sudo -u logsync -H podman run --rm \
    --userns=keep-id:uid=1000,gid=1000 \
    --env-file /opt/smb-s3-log-sync/.env \
    --read-only --tmpfs /tmp:rw,noexec,nosuid,size=64m \
    --cap-drop=ALL --security-opt=no-new-privileges:true \
    -v /opt/smb-s3-log-sync/config:/app/config:ro,z \
    -v /opt/smb-s3-log-sync/logs:/app/logs:rw,z \
    localhost/smb-s3-log-sync:latest \
    --config /app/config/targets.yaml --once
  ```

- [ ] **Verify `/opt/smb-s3-log-sync/logs/pending/manifest.txt` and WAL cleanup:**
  - Single append-only file shared across all runs (written after each `rclone copy` only when files were actually transferred).
  - One S3 key per line: `<S3_PREFIX>/<plant_name>/<bay_name>/<side>/<target.name>/<smb_share>[/<smb_subpath>][/<date_subpath>]/<file_rel_path>` (or `RESCAN <prefix>` promoted on startup if a previous run died mid-transfer, no bucket prefix, no IP, no JSON).
  - `/opt/smb-s3-log-sync/logs/inflight/` is private to `log_sync` and should be empty once a cycle finishes (never read by the external post-processor).
- [ ] **Verify objects landed in S3 under the exact expected keys:**
  - `s3://<S3_BUCKET>/<S3_PREFIX>/<plant_name>/<bay_name>/<side>/<target.name>/<smb_share>/...` mirroring the machine share layout with **no IP directory**.

---

## 7. Locking, Graceful Shutdown & Auth Lockout Safety

- [ ] **Single-instance lock (`logs/.sync.lock`):**
  - While the container is running, check `cat /opt/smb-s3-log-sync/logs/.sync.lock` → single line containing PID.
  - Run a second `--once` container sharing the same `logs/` mount → must fail immediately with **exit `11`** (`EXIT_LOCK_HELD`).
  - Run a second `--validate-only` container sharing the same `logs/` mount → must succeed with **exit `0`**.
- [ ] **Clean `SIGTERM` shutdown:**
  - Start the user unit (`LOGSYNC_UID=$(id -u logsync); sudo runuser -u logsync -- env XDG_RUNTIME_DIR="/run/user/${LOGSYNC_UID}" DBUS_SESSION_BUS_ADDRESS="unix:path=/run/user/${LOGSYNC_UID}/bus" systemctl --user start smb-s3-log-sync.service`) and stop it (`sudo -u logsync -H podman stop -t 15 smb-s3-log-sync` or `systemctl --user stop smb-s3-log-sync.service`).
  - Verify exit code is `0` (`sudo -u logsync -H podman inspect --format '{{.State.ExitCode}}' smb-s3-log-sync`) and no orphaned `rclone` processes remain.
- [ ] **Circuit breaker / `RestartPreventExitStatus=10 11 12 20`:**
  - Confirm `deploy/smb-s3-log-sync.rootless.container` is installed at `~logsync/.config/containers/systemd/smb-s3-log-sync.container` and `systemctl --user show -p RestartPreventExitStatus smb-s3-log-sync.service` includes `10 11 12 20`, so bad config (`10`), lock contention (`11`), missing binary (`12`), AD lockout (`20`), or all-local-targets quarantine (`20`) stop cleanly instead of restart-looping.

---

## 8. Host Healthcheck, Heartbeat & Cron Recovery (Rootless Podman + Root Cron)

- [ ] **Install the healthcheck script and cron job as `root`:**

  ```bash
  sudo install -o root -g root -m 0750 deploy/smb-s3-log-sync-healthcheck.sh /usr/local/sbin/smb-s3-log-sync-healthcheck.sh
  sudo install -o root -g root -m 0644 deploy/smb-s3-log-sync-healthcheck.cron /etc/cron.d/smb-s3-log-sync-healthcheck
  sudo touch /var/log/smb-s3-log-sync-healthcheck.log && sudo chmod 0640 /var/log/smb-s3-log-sync-healthcheck.log
  ```

- [ ] **Verify defaults at the top of `/usr/local/sbin/smb-s3-log-sync-healthcheck.sh`** match your host (`APP_DIR=/opt/smb-s3-log-sync`, `PODMAN_USER=logsync`, `CONTAINER_NAME=smb-s3-log-sync`, `SERVICE_NAME=smb-s3-log-sync.service`, `MANAGEMENT_MODE=systemd`).
- [ ] **Verify live heartbeat updates every ~10s:**

  ```bash
  watch -n 2 cat /opt/smb-s3-log-sync/logs/heartbeat.log
  ```

  *Expected:* `ts` increments every ~10s, `audit_ok=1`, `overdue_at=0` when idle or `> ts` when a worker is active.
- [ ] **Verify healthy healthcheck run as `root`:**

  ```bash
  sudo /usr/local/sbin/smb-s3-log-sync-healthcheck.sh
  sudo cat /run/smb-s3-log-sync-healthcheck/fail_count
  ```

  *Expected:* exit `0`, `fail_count` is `0`.
- [ ] **Verify 3-strike `podman kill` recovery (staging test):**
  1. `sudo -u logsync -H podman pause smb-s3-log-sync` (freezes `heartbeat.log` while keeping container active).
  2. Wait >45 seconds, then run `sudo /usr/local/sbin/smb-s3-log-sync-healthcheck.sh` 3 times.
  3. *Expected:* Runs 1–2 log `WARN` (`1/3`, `2/3` with `container_paused`); run 3 logs `ERROR`, executes `podman kill smb-s3-log-sync` as `logsync`, and `systemd --user` automatically recreates/restarts the service with a fresh PID and fresh `heartbeat.log`.
- [ ] **Verify stopped-service protection (no fight on manual stop):**
  1. Stop `smb-s3-log-sync.service`:

     ```bash
     LOGSYNC_UID=$(id -u logsync)
     sudo runuser -u logsync -- env XDG_RUNTIME_DIR="/run/user/${LOGSYNC_UID}" DBUS_SESSION_BUS_ADDRESS="unix:path=/run/user/${LOGSYNC_UID}/bus" systemctl --user stop smb-s3-log-sync.service
     ```

  2. Run `sudo /usr/local/sbin/smb-s3-log-sync-healthcheck.sh` 4 times.
  3. *Expected:* Service remains `inactive`, `fail_count` stays `0`.
- [ ] **Start service and verify `root` cron ticks every 2 minutes:**

  ```bash
  sudo runuser -u logsync -- env XDG_RUNTIME_DIR="/run/user/${LOGSYNC_UID}" DBUS_SESSION_BUS_ADDRESS="unix:path=/run/user/${LOGSYNC_UID}/bus" systemctl --user start smb-s3-log-sync.service
  sudo journalctl -u cron -n 20 --no-pager
  ```

---

## 9. Automated Container Test Suite

- [ ] **Run the full automated Podman test suite on the host** (covers UID 1000, read-only rootfs, env vars, `audit` + redaction, cross-container `flock`, clean `SIGTERM`, and `envinit` decryption):

  ```bash
  .venv/bin/python -m pytest tests/unit tests/integration tests/container/test_podman.py -v
  ```

  *Expected:* all tests pass with 0 failures/errors.
