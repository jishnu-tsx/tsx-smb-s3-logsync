# Production Deployment Guide — Fresh Ubuntu Server (Native `systemd` + Numeric Username `4515283`)

Step-by-step guide to deploy `smb-s3-log-sync` natively on Ubuntu Server (24.04 LTS+ recommended) **without Podman**, running under Linux user **`4515283`** with `systemd` sandboxing, `bin/envinit` in-memory secret reveal, daily zip-archived audit logs, automatic boot/failure recovery, and the `root`-run cron healthcheck.

---

## 1. Host Prerequisites, Numeric Username (`4515283`) & Time Sync

### 1.1 Install OS Packages & Official `rclone`

`pyproject.toml` requires **Python >= 3.11** (Ubuntu 24.04 ships Python 3.12). Install the official `rclone` release rather than an outdated distro `apt` package so SMB support and `rclone reveal` match `Containerfile` (`v1.76.1`).

```bash
sudo apt-get update && sudo apt-get upgrade -y
sudo apt-get install -y python3 python3-venv python3-pip curl unzip ca-certificates cron logrotate chrony

# Install official rclone (amd64; use linux-arm64 on ARM servers)
curl -fsSLO https://downloads.rclone.org/v1.76.1/rclone-v1.76.1-linux-amd64.zip
unzip -q rclone-v1.76.1-linux-amd64.zip
sudo install -o root -g root -m 0755 rclone-v1.76.1-linux-amd64/rclone /usr/local/bin/rclone
rm -rf rclone-v1.76.1-linux-amd64 rclone-v1.76.1-linux-amd64.zip

rclone --version
python3 --version
systemctl status chrony --no-pager
timedatectl status      # Confirm "System clock synchronized: yes" (required for AWS SigV4 & rollover windows)
```

*(On ARM64 servers, also rebuild `bin/envinit` from `../envinit` with `cargo build --release` before copying to `/opt/smb-s3-log-sync/bin/envinit`.)*

### 1.2 Resolve Numeric Username (`4515283`) Safely

> **Why special handling is required for `4515283`:**
> - `chown 4515283:...` treats an all-digit name as a **numeric UID**, NOT a username lookup (which breaks permissions if `4515283`'s real UID is e.g. `1001` or an AD-mapped UID).
> - `systemd`'s `User=4515283` also interprets all-digit values as a **numeric UID**, not a username lookup.
> - `useradd` rejects all-digit usernames unless `--badname` is passed.

Run this in your shell session to verify (or create) user `4515283` and resolve its exact numeric `SVC_UID` / `SVC_GID`:

```bash
SVC_USER="4515283"

# Check if username "4515283" already exists (match column 1 exactly, never match by UID)
if ! getent passwd "$SVC_USER" | awk -F: -v u="$SVC_USER" '$1 == u {found=1} END {exit !found}'; then
  sudo useradd --system --create-home --shell /usr/sbin/nologin --badname "$SVC_USER"
fi

SVC_UID=$(getent passwd "$SVC_USER" | awk -F: -v u="$SVC_USER" '$1 == u {print $3; exit}')
SVC_GID=$(getent passwd "$SVC_USER" | awk -F: -v u="$SVC_USER" '$1 == u {print $4; exit}')
echo "Resolved username=${SVC_USER} -> SVC_UID=${SVC_UID} SVC_GID=${SVC_GID}"
```

Confirm both `SVC_UID` and `SVC_GID` printed valid numbers before continuing. Throughout this guide, `chown "${SVC_UID}:${SVC_GID}"` and `sudo -H -u "#${SVC_UID}" -g "#${SVC_GID}"` are completely immune to numeric-username ambiguity.

### 1.3 Verify Network Connectivity

- Each factory machine's SMB port (`445/tcp`):
  ```bash
  nc -zv -w 3 10.10.1.11 445
  ```
- S3 endpoint (`443/tcp` or custom `S3_ENDPOINT`):
  ```bash
  curl -I --max-time 5 https://s3.ap-south-1.amazonaws.com
  ```

---

## 2. Install Application & Virtualenv under `/opt/smb-s3-log-sync`

Keep runtime files in `/opt/smb-s3-log-sync` (not under `/home/4515283`) so `systemd`'s `ProtectHome=true` and `ProtectSystem=strict` hardening work cleanly without blocking `logs/` or Python imports.

```bash
sudo mkdir -p /opt/smb-s3-log-sync/{config,logs}

# Copy smb-s3-log-sync source tree into /opt/smb-s3-log-sync
# (from your cloned repo directory, e.g. /tmp/repo/smb-s3-log-sync)
sudo cp -a /path/to/repo/smb-s3-log-sync/. /opt/smb-s3-log-sync/

# Create virtualenv and install package as user 4515283 (via numeric #UID/#GID)
sudo chown -R "${SVC_UID}:${SVC_GID}" /opt/smb-s3-log-sync
sudo -H -u "#${SVC_UID}" -g "#${SVC_GID}" python3 -m venv /opt/smb-s3-log-sync/.venv
sudo -H -u "#${SVC_UID}" -g "#${SVC_GID}" /opt/smb-s3-log-sync/.venv/bin/pip install --no-cache-dir /opt/smb-s3-log-sync

# Lock down permissions
sudo chmod 0750 /opt/smb-s3-log-sync /opt/smb-s3-log-sync/config /opt/smb-s3-log-sync/logs
sudo chmod 0755 /opt/smb-s3-log-sync/bin/envinit
```

---

## 3. Configure Secrets (`.env`) with `envinit`

`bin/envinit` executes Python and reveals any env var formatted as `<8-char-salt>+<rclone_obscured_value>` (using `[A-Za-z0-9_-]` characters) strictly in memory, keeping secrets obscured on disk.

1. Copy `.env.example` to `/opt/smb-s3-log-sync/.env`:

   ```bash
   sudo cp /opt/smb-s3-log-sync/.env.example /opt/smb-s3-log-sync/.env
   sudo chown "${SVC_UID}:${SVC_GID}" /opt/smb-s3-log-sync/.env
   sudo chmod 0600 /opt/smb-s3-log-sync/.env
   ```

2. Generate obscured values using host `rclone`:

   ```bash
   obscure_env() {
     local salt
     salt=$(tr -dc 'A-Za-z0-9_-' </dev/urandom | head -c 8)
     local obs
     obs=$(/usr/local/bin/rclone obscure "$1")
     printf '%s+%s\n' "$salt" "$obs"
   }

   obscure_env "plant-raw-logs"       # -> S3_BUCKET
   obscure_env "staging/line1"        # -> S3_PREFIX
   obscure_env "AKIA_YOUR_KEY_ID"     # -> AWS_ACCESS_KEY_ID
   obscure_env "YOUR_SECRET_KEY"      # -> AWS_SECRET_ACCESS_KEY
   ```

3. Edit `/opt/smb-s3-log-sync/.env`:

   ```ini
   AWS_ACCESS_KEY_ID=<salt>+<obscured>
   AWS_SECRET_ACCESS_KEY=<salt>+<obscured>

   S3_BUCKET=<salt>+<obscured>
   S3_PREFIX=<salt>+<obscured>
   S3_REGION=ap-south-1

   TIMEZONE=Asia/Kolkata
   SYNC_MAX_AGE=24h
   MAX_CONCURRENT_TARGETS=2
   MAX_CONCURRENT_PER_IP=1
   TICK_INTERVAL_SEC=1.0
   LOCK_FILE=/opt/smb-s3-log-sync/logs/.sync.lock
   LOG_DIR=/opt/smb-s3-log-sync/logs
   LOG_RETENTION_DAYS=30
   IDLE_ALERT_HOURS=24
   RCLONE_BINARY=/usr/local/bin/rclone
   EC2_METADATA_DISABLED=true
   ```

   > **Notes:**
   > - Do **not** quote values in `.env`; `systemd`'s `EnvironmentFile=` treats quotes literally if mixed across tools. Plain `KEY=value` lines work identically in both `systemd` and `bin/envinit --env-file`.
   > - **Using AWS CLI (`~/.aws`) fallback:** if `AWS_ACCESS_KEY_ID` and `AWS_SECRET_ACCESS_KEY` are omitted from `.env`, `log_sync` and `rclone` automatically fall back to `/home/4515283/.aws/credentials` or `/home/4515283/.aws/config` (readable because `deploy/smb-s3-log-sync.service` sets `ProtectHome=read-only` and does not override `HOME`). You can also set `AWS_PROFILE` / `AWS_SHARED_CREDENTIALS_FILE` / `AWS_CONFIG_FILE` in `.env`.

---

## 4. Configure `targets.yaml`

1. Copy the example config and restrict permissions:

   ```bash
   sudo cp /opt/smb-s3-log-sync/config/targets.example.yaml /opt/smb-s3-log-sync/config/targets.yaml
   sudo chown "${SVC_UID}:${SVC_GID}" /opt/smb-s3-log-sync/config/targets.yaml
   sudo chmod 0600 /opt/smb-s3-log-sync/config/targets.yaml
   ```

2. Generate `password_obscured` for each SMB machine password:

   ```bash
   /usr/local/bin/rclone obscure "SMB_PASSWORD"
   ```

   *(Note: `targets.yaml` uses raw `rclone obscure` output **without** an `8-char+` salt prefix.)*

3. Edit `/opt/smb-s3-log-sync/config/targets.yaml` and ensure every target satisfies schema rules:
   - `name`: `^[A-Za-z0-9_-]{1,64}$` (may repeat once for `TOP` and once for `BOT`, never duplicated on the same `side`)
   - `plant_name`: mandatory non-empty string (no `/`, `\`, `.`, `..`, or control chars)
   - `bay_name`: mandatory non-empty string (no `/`, `\`, `.`, `..`, or control chars)
   - `side`: mandatory `"TOP"` or `"BOT"`
   - `domain`: AD domain name (failed auth trips global exit `20` circuit breaker) or `null` (local Windows user; failed auth quarantines that credential key, exiting `20` only if all enabled targets are quarantined)
   - `daily_append`: `true` requires `min_age: null`; `false` supports `min_age` (e.g. `"90s"`)
   - `rollover_window_min`: when `date_format` is set and `rollover_window_min > 0`, must satisfy `rollover_window_min * 60 >= polling_interval_sec + min_age + timeout_sec`
   - `timeout_sec > contimeout_sec`

---

## 5. Validate Configuration & Run Staging Dry-Run as User `4515283`

Notice that manual CLI invocations use `bin/envinit --env-file ...` (whereas `systemd` loads `.env` via `EnvironmentFile=`). Run these commands using `#${SVC_UID}` so any files created in `logs/` have the exact service ownership:

1. **Validate config and `envinit` decryption (`exit 0` expected):**

   ```bash
   sudo -H -u "#${SVC_UID}" -g "#${SVC_GID}" \
     env XDG_CACHE_HOME=/tmp/rclone-cache XDG_CONFIG_HOME=/tmp/rclone-config RCLONE_TEMP_DIR=/tmp \
     /opt/smb-s3-log-sync/bin/envinit --env-file /opt/smb-s3-log-sync/.env \
     /opt/smb-s3-log-sync/.venv/bin/python -m log_sync.main \
     --config /opt/smb-s3-log-sync/config/targets.yaml --validate-only
   ```

2. **Run a single `--dry-run --once` pass:**

   ```bash
   sudo -H -u "#${SVC_UID}" -g "#${SVC_GID}" \
     env XDG_CACHE_HOME=/tmp/rclone-cache XDG_CONFIG_HOME=/tmp/rclone-config RCLONE_TEMP_DIR=/tmp \
     /opt/smb-s3-log-sync/bin/envinit --env-file /opt/smb-s3-log-sync/.env \
     /opt/smb-s3-log-sync/.venv/bin/python -m log_sync.main \
     --config /opt/smb-s3-log-sync/config/targets.yaml --dry-run --once
   ```

3. **Verify:**
   - All enabled `TOP/...` and `BOT/...` targets logged `status=ok` or `status=idle`.
   - `/opt/smb-s3-log-sync/logs/runs/$(TZ=Asia/Kolkata date +%F).jsonl` shows `dst:<S3_BUCKET>/<S3_PREFIX>/<side>/<target.name>/<smb_share>/...` with **no machine IP** in the destination URI and all secrets redacted.
   - `/opt/smb-s3-log-sync/logs/pending/` was **not** created during `--dry-run`.

4. **Run one live `--once` pass** (without `--dry-run`) and confirm:
   - Objects appear in S3 under `s3://<S3_BUCKET>/<S3_PREFIX>/<side>/<target.name>/<smb_share>/...`.
   - `/opt/smb-s3-log-sync/logs/pending/manifest.txt` has appended lines for each copied file (`<S3_PREFIX>/<side>/<target.name>/<smb_share>/.../<file>`).

---

## 6. Install & Enable Native `systemd` Service

Install [deploy/smb-s3-log-sync.service](file:///mnt/windows/techstax/codebases/rclone-smb-stripped/final-repo/smb-s3-log-sync/deploy/smb-s3-log-sync.service), substituting the resolved numeric `SVC_UID` and `SVC_GID` into `User=` and `Group=`:

1. Install and inspect the generated unit file:

   ```bash
   sed -e "s/__SVC_UID__/${SVC_UID}/g" -e "s/__SVC_GID__/${SVC_GID}/g" \
     /opt/smb-s3-log-sync/deploy/smb-s3-log-sync.service | \
     sudo tee /etc/systemd/system/smb-s3-log-sync.service >/dev/null
   sudo chmod 0644 /etc/systemd/system/smb-s3-log-sync.service

   sudo systemctl daemon-reload
   sudo systemd-analyze verify /etc/systemd/system/smb-s3-log-sync.service
   sudo systemctl cat smb-s3-log-sync.service
   ```

2. Enable at boot and start the service:

   ```bash
   sudo systemctl enable --now smb-s3-log-sync.service cron chrony
   sudo systemctl status smb-s3-log-sync.service --no-pager
   sudo journalctl -u smb-s3-log-sync.service -n 30 --no-pager
   ```

3. **Verify automatic startup on server reboot:**
   - Confirm `systemctl is-enabled smb-s3-log-sync.service` reports `enabled`.
   - Test an actual server reboot (`sudo reboot`) and confirm without manual intervention:
     ```bash
     sudo systemctl status smb-s3-log-sync.service --no-pager   # active (running)
     systemctl show -p MainPID --value smb-s3-log-sync.service # non-zero PID
     cat /opt/smb-s3-log-sync/logs/heartbeat.log               # fresh ts after boot
     ```
   - *(On unclean power loss, the kernel automatically releases the old `flock` on `/opt/smb-s3-log-sync/logs/.sync.lock` at reboot, and `SyncScheduler` promotes any leftover WAL markers in `logs/inflight/` into `logs/pending/manifest.txt` as `RESCAN <prefix>` before starting workers.)*

---

## 7. Install `root`-Run Native `systemd` Healthcheck, Cron & Logrotate

[deploy/smb-s3-log-sync-healthcheck.sh](file:///mnt/windows/techstax/codebases/rclone-smb-stripped/final-repo/smb-s3-log-sync/deploy/smb-s3-log-sync-healthcheck.sh) monitors `smb-s3-log-sync.service` directly via `systemctl` and `/proc/<MainPID>` (no Podman needed). It runs every 2 minutes as `root` via `/etc/cron.d/smb-s3-log-sync-healthcheck`.

1. Install the healthcheck script, cron entry, and log file:

   ```bash
   sudo install -o root -g root -m 0750 /opt/smb-s3-log-sync/deploy/smb-s3-log-sync-healthcheck.sh \
     /usr/local/sbin/smb-s3-log-sync-healthcheck.sh
   sudo install -o root -g root -m 0644 /opt/smb-s3-log-sync/deploy/smb-s3-log-sync-healthcheck.cron \
     /etc/cron.d/smb-s3-log-sync-healthcheck
   sudo touch /var/log/smb-s3-log-sync-healthcheck.log
   sudo chown root:adm /var/log/smb-s3-log-sync-healthcheck.log 2>/dev/null || sudo chown root:root /var/log/smb-s3-log-sync-healthcheck.log
   sudo chmod 0640 /var/log/smb-s3-log-sync-healthcheck.log
   ```

2. Configure `logrotate` at `/etc/logrotate.d/smb-s3-log-sync-healthcheck`:

   ```conf
   /var/log/smb-s3-log-sync-healthcheck.log {
       weekly
       rotate 8
       compress
       delaycompress
       missingok
       notifempty
       create 0640 root adm
   }
   ```

3. Verify healthy operation immediately:

   ```bash
   cat /opt/smb-s3-log-sync/logs/heartbeat.log
   sudo /usr/local/sbin/smb-s3-log-sync-healthcheck.sh
   sudo cat /run/smb-s3-log-sync-healthcheck/fail_count   # Expected: 0
   sudo journalctl -u cron -n 20 --no-pager
   ```

4. **Verify 3-strike hang detection & automatic `systemd` restart (staging test):**
   1. Freeze the running process with `SIGSTOP`:
      ```bash
      MAIN_PID=$(systemctl show -p MainPID --value smb-s3-log-sync.service)
      sudo kill -STOP "$MAIN_PID"
      ```
   2. Wait 50 seconds (past `MAX_HEARTBEAT_AGE_SEC=45`), then run:
      ```bash
      for i in 1 2 3; do sudo /usr/local/sbin/smb-s3-log-sync-healthcheck.sh; done
      ```
   3. Confirm `/var/log/smb-s3-log-sync-healthcheck.log` shows two `WARN` lines (`1/3`, `2/3` with `main_process_stopped;heartbeat_stale`) followed by `ERROR` (`3/3`) triggering `systemctl kill --kill-who=all -s SIGKILL smb-s3-log-sync.service`, and `systemd` spawns a new `MainPID` after `RestartSec=30`:
      ```bash
      tail -n 10 /var/log/smb-s3-log-sync-healthcheck.log
      sleep 35
      sudo systemctl status smb-s3-log-sync.service --no-pager   # active (running) with new MainPID
      cat /opt/smb-s3-log-sync/logs/heartbeat.log
      ```

5. **Verify manual-stop protection:**
   ```bash
   sudo systemctl stop smb-s3-log-sync.service
   for i in 1 2 3 4; do sudo /usr/local/sbin/smb-s3-log-sync-healthcheck.sh; done
   sudo systemctl is-active smb-s3-log-sync.service        # Expected: inactive
   sudo cat /run/smb-s3-log-sync-healthcheck/fail_count   # Expected: 0
   sudo systemctl start smb-s3-log-sync.service
   ```

---

## 8. Daily Audit Rotation, External Post-Processor & Alerting

- **Daily audit logs & midnight zip archiving (`src/log_sync/audit.py` + `main.py`):**
  - Daily files are written to `/opt/smb-s3-log-sync/logs/audit-YYYY-MM-DD.csv` and `/opt/smb-s3-log-sync/logs/runs/YYYY-MM-DD.jsonl` using `TIMEZONE` (`Asia/Kolkata`).
  - At startup and every 24 hours at `TIMEZONE` midnight, prior days' CSV and JSONL files are atomically archived into `/opt/smb-s3-log-sync/logs/audit-YYYY-MM-DD.zip` and the unarchived originals are removed; archives older than `LOG_RETENTION_DAYS` are pruned automatically.
  - Both audit write failures and midnight rotation failures set `audit_ok=0` in `heartbeat.log`, causing the healthcheck to log `audit_log_write_failed`.
- **Pending copy manifest (`/opt/smb-s3-log-sync/logs/pending/manifest.txt`):**
  - Keep `logs/inflight/` private to `log_sync`. After each live `rclone copy` transferring 1+ files, S3 keys (`<S3_PREFIX>/<side>/<target.name>/<smb_share>[/<smb_subpath>][/<date_subpath>]/<file>`) are appended and `fsync`ed to `manifest.txt` (with crash recovery inserting `RESCAN <prefix>`).
- **Fatal exit alerts (`RestartPreventExitStatus=10 11 12 20`):**
  - Exit `20` (AD lockout or all local targets quarantined) stops `smb-s3-log-sync.service` cleanly without restarting. Attach an `OnFailure=` unit drop-in in `/etc/systemd/system/smb-s3-log-sync.service.d/alert.conf` and monitor `CRITICAL` entries in `/var/log/smb-s3-log-sync-healthcheck.log`.

---

## 9. Day-2 Operations: Upgrades & Diagnostics

*(Run inside a shell where `SVC_USER="4515283"`, `SVC_UID`, and `SVC_GID` are resolved as in Section 1.2.)*

1. **Updating `targets.yaml` or `.env`:**

   ```bash
   sudo -H -u "#${SVC_UID}" -g "#${SVC_GID}" \
     env XDG_CACHE_HOME=/tmp/rclone-cache XDG_CONFIG_HOME=/tmp/rclone-config RCLONE_TEMP_DIR=/tmp \
     /opt/smb-s3-log-sync/bin/envinit --env-file /opt/smb-s3-log-sync/.env \
     /opt/smb-s3-log-sync/.venv/bin/python -m log_sync.main \
     --config /opt/smb-s3-log-sync/config/targets.yaml --validate-only

   sudo systemctl restart smb-s3-log-sync.service
   ```

2. **Updating Python code:**

   ```bash
   sudo cp -a /path/to/repo/smb-s3-log-sync/src /opt/smb-s3-log-sync/
   sudo cp /path/to/repo/smb-s3-log-sync/pyproject.toml /opt/smb-s3-log-sync/
   sudo chown -R "${SVC_UID}:${SVC_GID}" /opt/smb-s3-log-sync
   sudo -H -u "#${SVC_UID}" -g "#${SVC_GID}" /opt/smb-s3-log-sync/.venv/bin/pip install --no-cache-dir --no-deps /opt/smb-s3-log-sync
   sudo systemctl restart smb-s3-log-sync.service
   ```

3. **Useful diagnostic commands:**
   - Service logs: `sudo journalctl -u smb-s3-log-sync.service -f`
   - Daily audit JSONL: `tail -f "/opt/smb-s3-log-sync/logs/runs/$(TZ=Asia/Kolkata date +%F).jsonl"`
   - Heartbeat state: `cat /opt/smb-s3-log-sync/logs/heartbeat.log`
   - Healthcheck log: `tail -n 50 /var/log/smb-s3-log-sync-healthcheck.log`
