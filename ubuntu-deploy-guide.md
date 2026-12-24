# Production Deployment Guide — Ubuntu Server (Native `systemd` from `/home/4515283`)

Step-by-step guide to deploy `smb-s3-log-sync` natively on Ubuntu Server **without Podman**, running directly from user **`4515283`'s home directory** (e.g. `/home/4515283/.../smb-s3-log-sync`) under `systemd`, with `bin/envinit` in-memory secret reveal, daily zip-archived audit logs, automatic boot/failure recovery, and the `root`-run cron healthcheck.

---

## 1. Host Prerequisites, Numeric Username (`4515283`) & Pre-Flight Checks

### 1.1 Install OS Packages & Official `rclone` (Do Not Use `snap`)

`pyproject.toml` requires **Python >= 3.11** (Ubuntu 24.04 ships Python 3.12). Install the official `rclone` binary rather than an outdated `apt` package or confined `snap` package (Snap AppArmor confinement often throws `Permission denied` on paths/env).

```bash
sudo apt-get update && sudo apt-get upgrade -y
sudo apt-get install -y python3 python3-venv python3-pip curl unzip ca-certificates cron logrotate chrony

# Install official rclone (amd64; use linux-arm64 on ARM servers)
curl -fsSLO https://downloads.rclone.org/v1.76.1/rclone-v1.76.1-linux-amd64.zip
unzip -q rclone-v1.76.1-linux-amd64.zip
sudo install -o root -g root -m 0755 rclone-v1.76.1-linux-amd64/rclone /usr/local/bin/rclone
rm -rf rclone-v1.76.1-linux-amd64 rclone-v1.76.1-linux-amd64.zip

which rclone && rclone --version
python3 --version
systemctl status chrony --no-pager
timedatectl status      # Confirm "System clock synchronized: yes" (required for AWS SigV4 & rollover windows)
```

*(On ARM64 servers, rebuild `bin/envinit` from `../envinit` with `cargo build --release` and copy it to `bin/envinit`.)*

### 1.2 Set `APP_DIR` & Resolve Numeric Username (`4515283`)

> **Why numeric username `4515283` needs explicit UID/GID resolution:**
>
> - `chown 4515283:...` treats an all-digit name as a **numeric UID**, NOT a username lookup.
> - `systemd` `User=4515283` also treats all-digit values as a **numeric UID**, NOT a username lookup.
> - Always resolve `SVC_UID` / `SVC_GID` by matching column 1 (`$1 == "4515283"`) in `getent passwd`.

Run these inside your `smb-s3-log-sync/` folder under `/home/4515283`:

```bash
cd /home/4515283/smb-s3-log-sync   # Or your exact path to smb-s3-log-sync
APP_DIR="$PWD"
SVC_USER="4515283"

if ! getent passwd "$SVC_USER" | awk -F: -v u="$SVC_USER" '$1 == u {found=1} END {exit !found}'; then
  sudo useradd --system --create-home --shell /usr/sbin/nologin --badname "$SVC_USER"
fi

SVC_UID=$(getent passwd "$SVC_USER" | awk -F: -v u="$SVC_USER" '$1 == u {print $3; exit}')
SVC_GID=$(getent passwd "$SVC_USER" | awk -F: -v u="$SVC_USER" '$1 == u {print $4; exit}')
echo "APP_DIR=${APP_DIR} SVC_USER=${SVC_USER} SVC_UID=${SVC_UID} SVC_GID=${SVC_GID}"
```

### 1.3 Check Mount Options (`noexec`) & Fix Any `Permission denied` Issues

Before running anything, verify `/home` is not mounted `noexec` and ensure execute bits & ownership are clean:

```bash
# Confirm target filesystem allows executing binaries (must NOT contain 'noexec')
findmnt -no OPTIONS -T "$APP_DIR"

# Fix execute bits on binaries/scripts (often stripped when copied or zipped)
chmod 0755 "$APP_DIR/bin/envinit" "$APP_DIR/deploy/smb-s3-log-sync-healthcheck.sh"

# Repair ownership in case git/cp/dry-run was previously invoked with sudo (as root)
sudo chown -R "${SVC_UID}:${SVC_GID}" "$APP_DIR"
```

### 1.4 Verify Network Connectivity

- Each factory machine's SMB port (`445/tcp`):

  ```bash
  nc -zv -w 3 10.10.1.11 445
  ```

- S3 endpoint (`443/tcp` or custom `S3_ENDPOINT`):

  ```bash
  curl -I --max-time 5 https://s3.ap-south-1.amazonaws.com
  ```

---

## 2. Create Virtualenv & Directories Inside `$APP_DIR`

If you are already logged in as user `4515283`, run Python/venv commands directly **without `sudo`** (so files in `.venv/`, `logs/`, and `/tmp` are owned by `4515283`, not `root`):

```bash
mkdir -p "$APP_DIR/config" "$APP_DIR/logs"
python3 -m venv "$APP_DIR/.venv"
"$APP_DIR/.venv/bin/pip" install --no-cache-dir "$APP_DIR"
chmod 0750 "$APP_DIR/config" "$APP_DIR/logs"
```

*(If running from a separate admin account instead of `4515283`, prefix commands with `sudo -H -u "#${SVC_UID}" -g "#${SVC_GID}"`.)*

---

## 3. Configure Secrets (`.env`) with `envinit`

`bin/envinit` executes Python and reveals any env var formatted as `<8-char-salt>+<rclone_obscured_value>` (using `[A-Za-z0-9_-]` characters) strictly in memory, keeping secrets obscured on disk.

1. Copy `.env.example` to `$APP_DIR/.env`:

   ```bash
   cp "$APP_DIR/.env.example" "$APP_DIR/.env"
   chmod 0600 "$APP_DIR/.env"
   ```

2. Generate obscured values using `/usr/local/bin/rclone`:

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

3. Edit `$APP_DIR/.env` (replace `/home/4515283/smb-s3-log-sync` if your `$APP_DIR` differs):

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
   LOCK_FILE=./logs/.sync.lock
   LOG_DIR=./logs
   LOG_RETENTION_DAYS=30
   IDLE_ALERT_HOURS=24
   RCLONE_BINARY=/usr/local/bin/rclone
   EC2_METADATA_DISABLED=true
   ```

   > **Notes:**
   > - Relative `LOCK_FILE=./logs/.sync.lock` and `LOG_DIR=./logs` work automatically because `systemd` sets `WorkingDirectory=$APP_DIR` (or you can set absolute paths inside `$APP_DIR/logs`).
   > - Do **not** quote values in `.env`; `systemd`'s `EnvironmentFile=` passes quotes literally. Plain `KEY=value` lines work identically in both `systemd` and `bin/envinit --env-file`.
   > - Do **not** put `HOME=/tmp` in `.env` if you want AWS CLI (`~/.aws`) fallback.
   > - **Using AWS CLI (`~/.aws`) fallback:** if `AWS_ACCESS_KEY_ID` and `AWS_SECRET_ACCESS_KEY` are omitted from `.env`, `log_sync` and `rclone` automatically read `/home/4515283/.aws/credentials` or `/home/4515283/.aws/config` (allowed by `ProtectHome=false` in [deploy/smb-s3-log-sync.service](file:///mnt/windows/techstax/codebases/rclone-smb-stripped/final-repo/smb-s3-log-sync/deploy/smb-s3-log-sync.service)).

---

## 4. Configure `config/targets.yaml`

1. Copy the example config and restrict permissions:

   ```bash
   cp "$APP_DIR/config/targets.example.yaml" "$APP_DIR/config/targets.yaml"
   chmod 0600 "$APP_DIR/config/targets.yaml"
   ```

2. Generate `password_obscured` for each SMB machine password:

   ```bash
   /usr/local/bin/rclone obscure "SMB_PASSWORD"
   ```

   *(Note: `targets.yaml` uses raw `rclone obscure` output **without** an `8-char+` salt prefix.)*

3. Ensure every target satisfies schema rules:
   - `name`: `^[A-Za-z0-9_-]{1,64}$` (unique per `(plant_name, bay_name, side)` — may repeat across different plants, bays, or `TOP`/`BOT` sides)
   - `plant_name`: mandatory non-empty string (no `/`, `\`, `.`, `..`, or control chars)
   - `bay_name`: mandatory non-empty string (no `/`, `\`, `.`, `..`, or control chars)
   - `side`: mandatory `"TOP"` or `"BOT"`
   - `domain`: AD domain name (failed auth trips global exit `20` circuit breaker) or `null` (local Windows user)
   - `daily_append`: `true` requires `min_age: null`; `false` supports `min_age` (e.g. `"90s"`)
   - `rollover_window_min`: when `date_format` is set and `rollover_window_min > 0`, must satisfy `rollover_window_min * 60 >= polling_interval_sec + min_age + timeout_sec`
   - `timeout_sec > contimeout_sec`

---

## 5. Validate & Run Staging Dry-Run Directly as `4515283`

Run these directly as user **`4515283`** (**without `sudo`**) so `logs/` and temp caches remain owned by `4515283`:

1. **Validate config and `envinit` decryption (`exit 0` expected):**

   ```bash
   cd "$APP_DIR"
   ./bin/envinit --env-file .env .venv/bin/python -m log_sync.main \
     --config config/targets.yaml --validate-only
   ```

2. **Run a single `--dry-run --once` pass:**

   ```bash
   ./bin/envinit --env-file .env .venv/bin/python -m log_sync.main \
     --config config/targets.yaml --dry-run --once
   ```

3. **Verify:**
   - All enabled `plant/bay/TOP/...` and `plant/bay/BOT/...` targets logged `status=ok` or `status=idle`.
   - `./logs/runs/$(TZ=Asia/Kolkata date +%F).jsonl` shows `dst:<S3_BUCKET>/<S3_PREFIX>/<plant_name>/<bay_name>/<side>/<target.name>/<smb_share>/...` with **no machine IP** in the destination URI and all secrets redacted.
   - `./logs/pending/` was **not** created during `--dry-run`.

4. **Run one live `--once` pass** (without `--dry-run`) and confirm:
   - Objects appear in S3 under `s3://<S3_BUCKET>/<S3_PREFIX>/<plant_name>/<bay_name>/<side>/<target.name>/<smb_share>/...`.
   - `./logs/pending/manifest.txt` has appended lines for each copied file (`<S3_PREFIX>/<plant_name>/<bay_name>/<side>/<target.name>/<smb_share>/.../<file>`).

---

## 6. Install & Enable Native `systemd` Service

Install [deploy/smb-s3-log-sync.service](file:///mnt/windows/techstax/codebases/rclone-smb-stripped/final-repo/smb-s3-log-sync/deploy/smb-s3-log-sync.service), substituting `$APP_DIR`, `$SVC_UID`, and `$SVC_GID` (`sed` uses `|` as delimiter so slashes in `$APP_DIR` work cleanly):

```bash
sed \
  -e "s|__APP_DIR__|${APP_DIR}|g" \
  -e "s|__SVC_UID__|${SVC_UID}|g" \
  -e "s|__SVC_GID__|${SVC_GID}|g" \
  "$APP_DIR/deploy/smb-s3-log-sync.service" | \
  sudo tee /etc/systemd/system/smb-s3-log-sync.service >/dev/null

sudo chmod 0644 /etc/systemd/system/smb-s3-log-sync.service
sudo systemctl daemon-reload
sudo systemd-analyze verify /etc/systemd/system/smb-s3-log-sync.service
sudo systemctl cat smb-s3-log-sync.service
```

Ensure `4515283` owns everything under `$APP_DIR` before starting `systemd` (especially if any test was ever run with `sudo`):

```bash
sudo chown -R "${SVC_UID}:${SVC_GID}" "$APP_DIR"
sudo systemctl enable --now smb-s3-log-sync.service cron chrony
sudo systemctl status smb-s3-log-sync.service --no-pager
sudo journalctl -u smb-s3-log-sync.service -n 30 --no-pager
```

### Verify Automatic Startup on Server Reboot

```bash
systemctl is-enabled smb-s3-log-sync.service   # Expected: enabled
sudo reboot
```

After reboot (without running anything manually):

```bash
sudo systemctl status smb-s3-log-sync.service --no-pager   # active (running)
systemctl show -p MainPID --value smb-s3-log-sync.service # non-zero PID
cat "$APP_DIR/logs/heartbeat.log"                         # fresh ts after boot
```

---

## 7. Install `root`-Run Native `systemd` Healthcheck, Cron & Logrotate

[deploy/smb-s3-log-sync-healthcheck.sh](file:///mnt/windows/techstax/codebases/rclone-smb-stripped/final-repo/smb-s3-log-sync/deploy/smb-s3-log-sync-healthcheck.sh) monitors `smb-s3-log-sync.service` directly via `systemctl` and `/proc/<MainPID>`. It runs every 2 minutes as `root` via `/etc/cron.d/smb-s3-log-sync-healthcheck`.

1. Install the healthcheck script with `APP_DIR` set to your exact `$APP_DIR` path:

   ```bash
   sed "s|^APP_DIR=.*|APP_DIR=\"\${APP_DIR:-${APP_DIR}}\"|" \
     "$APP_DIR/deploy/smb-s3-log-sync-healthcheck.sh" | \
     sudo tee /usr/local/sbin/smb-s3-log-sync-healthcheck.sh >/dev/null
   sudo chown root:root /usr/local/sbin/smb-s3-log-sync-healthcheck.sh
   sudo chmod 0750 /usr/local/sbin/smb-s3-log-sync-healthcheck.sh

   sudo install -o root -g root -m 0644 "$APP_DIR/deploy/smb-s3-log-sync-healthcheck.cron" \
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

3. Verify healthy operation:

   ```bash
   cat "$APP_DIR/logs/heartbeat.log"
   sudo /usr/local/sbin/smb-s3-log-sync-healthcheck.sh
   sudo cat /run/smb-s3-log-sync-healthcheck/fail_count   # Expected: 0
   sudo journalctl -u cron -n 20 --no-pager
   ```

4. **Verify 3-strike hang detection & automatic `systemd` restart (staging test):**

   ```bash
   MAIN_PID=$(systemctl show -p MainPID --value smb-s3-log-sync.service)
   sudo kill -STOP "$MAIN_PID"
   sleep 50
   for i in 1 2 3; do sudo /usr/local/sbin/smb-s3-log-sync-healthcheck.sh; done
   tail -n 10 /var/log/smb-s3-log-sync-healthcheck.log
   sleep 35
   sudo systemctl status smb-s3-log-sync.service --no-pager   # active (running) with new MainPID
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
  - Daily files are written to `$APP_DIR/logs/audit-YYYY-MM-DD.csv` and `$APP_DIR/logs/runs/YYYY-MM-DD.jsonl` using `TIMEZONE` (`Asia/Kolkata`).
  - At startup and every 24 hours at `TIMEZONE` midnight, prior days' CSV and JSONL files are atomically archived into `$APP_DIR/logs/audit-YYYY-MM-DD.zip` and originals are deleted; archives older than `LOG_RETENTION_DAYS` are pruned automatically.
  - Both write and rotation failures flip `audit_ok=0` in `heartbeat.log`.
- **Pending copy manifest (`$APP_DIR/logs/pending/manifest.txt`):**
  - Keep `logs/inflight/` private to `log_sync`. After each live `rclone copy` transferring 1+ files, S3 keys (`<S3_PREFIX>/<plant_name>/<bay_name>/<side>/<target.name>/<smb_share>[/<smb_subpath>][/<date_subpath>]/<file>`) are appended and `fsync`ed to `manifest.txt` (or `RESCAN <prefix>` on crash recovery).
- **Fatal exit alerts (`RestartPreventExitStatus=10 11 12 20`):**
  - Exit `20` stops `smb-s3-log-sync.service` cleanly without restarting. Attach an `OnFailure=` unit drop-in in `/etc/systemd/system/smb-s3-log-sync.service.d/alert.conf` and monitor `CRITICAL` lines in `/var/log/smb-s3-log-sync-healthcheck.log`.

---

## 9. Day-2 Operations: Upgrades & Diagnostics

1. **Updating `targets.yaml` or `.env`:**

   ```bash
   cd "$APP_DIR"
   ./bin/envinit --env-file .env .venv/bin/python -m log_sync.main --config config/targets.yaml --validate-only
   sudo systemctl restart smb-s3-log-sync.service
   ```

2. **Updating Python code:**

   ```bash
   cd "$APP_DIR"
   git pull --ff-only   # or copy updated src/ and pyproject.toml
   "$APP_DIR/.venv/bin/pip" install --no-cache-dir --no-deps "$APP_DIR"
   sudo systemctl restart smb-s3-log-sync.service
   ```

3. **Diagnostic commands:**
   - Service logs: `sudo journalctl -u smb-s3-log-sync.service -f`
   - Daily audit JSONL: `tail -f "$APP_DIR/logs/runs/$(TZ=Asia/Kolkata date +%F).jsonl"`
   - Heartbeat state: `cat "$APP_DIR/logs/heartbeat.log"`
   - Healthcheck log: `tail -n 50 /var/log/smb-s3-log-sync-healthcheck.log`

sed "s|^APP_DIR=.*|APP_DIR=\"\${APP_DIR:-${APP_DIR}}\"|" \
  "$APP_DIR/deploy/smb-s3-log-sync-healthcheck.sh" | \
  sudo tee /usr/local/sbin/smb-s3-log-sync-healthcheck.sh >/dev/null
sudo chown root:root /usr/local/sbin/smb-s3-log-sync-healthcheck.sh
sudo chmod 0750 /usr/local/sbin/smb-s3-log-sync-healthcheck.sh

smb-s3-log-sync/.venv/bin/python3 -c 'from log_sync.runner import probe_smb_clock_skew; print(probe_smb_clock_skew("<WIN_IP>", 445))'
