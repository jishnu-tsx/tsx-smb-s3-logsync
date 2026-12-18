# Production Deployment Guide — Fresh Ubuntu Server (Rootless Podman + Root Healthcheck)

Step-by-step guide to deploy `smb-s3-log-sync` cleanly on a fresh Ubuntu Server (24.04 LTS+ recommended for native Podman Quadlet support) running the container **rootlessly** under a dedicated unprivileged user (`logsync`), with hardened read-only containers, obscured secrets (`envinit`), `systemd --user` auto-restart (with boot lingering), and the **host-side heartbeat monitor running as `root` via `/etc/cron.d`**.

---

## 1. Host Prerequisites, Service User & OS Hardening

### 1.1 Install Required Packages & Verify Time Sync

Rootless user Quadlet (`~/.config/containers/systemd/*.container`) requires **Podman >= 4.4** (included in Ubuntu 24.04 LTS) plus rootless user-namespace/network helpers and `dbus-user-session`.

```bash
sudo apt-get update && sudo apt-get upgrade -y
sudo apt-get install -y podman uidmap slirp4netns dbus-user-session ca-certificates cron logrotate chrony
podman --version        # Must be >= 4.4 for Quadlet
systemctl status chrony --no-pager
timedatectl status      # Confirm "System clock synchronized: yes" (required for AWS SigV4 & rollover windows)
```

### 1.2 Create the Dedicated Rootless User (`logsync`) & Enable Linger

Run the container under a dedicated unprivileged account (`logsync`) rather than `root`, while enabling `systemd` linger so `logsync`'s user services start automatically on server boot and survive user logout.

```bash
sudo useradd --create-home --shell /bin/bash logsync

# Verify subordinate UID/GID ranges exist for rootless Podman
grep '^logsync:' /etc/subuid /etc/subgid
# If either line is missing, allocate a range:
# sudo usermod --add-subuids 100000-165535 --add-subgids 100000-165535 logsync

# Required so systemd --user starts at boot without an interactive SSH login
sudo loginctl enable-linger logsync
loginctl show-user logsync -p Linger   # Expected: Linger=yes
```

Wait a few seconds (or verify `/run/user/$(id -u logsync)/bus` exists) before running `systemctl --user` commands for `logsync`.

### 1.3 Verify Network Connectivity

From the Ubuntu host, confirm reachability to:

- Each factory machine's SMB port (`445/tcp`):

  ```bash
  nc -zv -w 3 10.10.1.11 445
  ```

- S3 endpoint (`443/tcp` or custom `S3_ENDPOINT`):

  ```bash
  curl -I --max-time 5 https://s3.ap-south-1.amazonaws.com
  ```

---

## 2. Create Production Directory Layout (`/opt/smb-s3-log-sync`)

Keep application runtime files isolated under `/opt/smb-s3-log-sync` (owned by `logsync:logsync`) and host-admin healthcheck scripts/logs in standard FHS locations (`/usr/local/sbin`, `/etc/cron.d`, `/run`, `/var/log`).

Because `deploy/smb-s3-log-sync.rootless.container` sets `UserNS=keep-id:uid=1000,gid=1000`, host UID/GID of `logsync` maps cleanly to UID/GID `1000` inside the container (matching `USER 1000:1000` in `Containerfile`).

```bash
sudo mkdir -p /opt/smb-s3-log-sync/{config,logs}
sudo chown -R logsync:logsync /opt/smb-s3-log-sync
sudo chmod 0750 /opt/smb-s3-log-sync /opt/smb-s3-log-sync/config /opt/smb-s3-log-sync/logs
```

---

## 3. Build the Rootless Container Image (`logsync`)

Rootless Podman stores images in `~logsync/.local/share/containers/storage`. Build and verify the image **as `logsync`**, not `root`.

1. Make the cloned/copied repository readable by `logsync` (for example under `/opt/smb-s3-log-sync-src`):

   ```bash
   sudo chmod -R a+rX /opt/smb-s3-log-sync-src
   ```

2. *(Only if deploying on non-x86_64 such as ARM64)* rebuild `bin/envinit` from `../envinit` before building the container image:

   ```bash
   # Skip on x86_64 — bin/envinit is already prebuilt for Linux x86_64
   (cd /opt/smb-s3-log-sync-src/envinit && cargo build --release)
   cp /opt/smb-s3-log-sync-src/envinit/target/release/envinit /opt/smb-s3-log-sync-src/smb-s3-log-sync/bin/envinit
   chmod 0755 /opt/smb-s3-log-sync-src/smb-s3-log-sync/bin/envinit
   ```

3. Build the rootless Podman image as `logsync`:

   ```bash
   sudo -u logsync -H bash -c '
     cd /opt/smb-s3-log-sync-src/smb-s3-log-sync && \
     podman build -f Containerfile -t localhost/smb-s3-log-sync:latest .
   '
   ```

4. Verify the image runs `rclone` and `envinit` as UID `1000` inside `--userns=keep-id:uid=1000,gid=1000` with no baked secrets:

   ```bash
   sudo -u logsync -H podman run --rm \
     --userns=keep-id:uid=1000,gid=1000 \
     --entrypoint python \
     localhost/smb-s3-log-sync:latest -c \
     "import os, subprocess; assert os.getuid() == 1000; \
      assert not os.path.exists('/app/.env'); \
      assert not os.path.exists('/app/config/targets.yaml'); \
      print(subprocess.check_output(['rclone', '--version'], text=True).splitlines()[0])"
   ```

---

## 4. Configure Secrets (`.env`) with `envinit`

`envinit` runs inside the container before Python and transparently reveals any env var formatted as `<8-char-salt>+<rclone_obscured_value>` (using `[A-Za-z0-9_-]` characters), keeping secrets obscured on disk.

1. Copy `.env.example` to `/opt/smb-s3-log-sync/.env` and restrict permissions to `logsync`:

   ```bash
   sudo cp /opt/smb-s3-log-sync-src/smb-s3-log-sync/.env.example /opt/smb-s3-log-sync/.env
   sudo chown logsync:logsync /opt/smb-s3-log-sync/.env
   sudo chmod 0600 /opt/smb-s3-log-sync/.env
   ```

2. Generate obscured values using `logsync`'s container `rclone`:

   ```bash
   obscure_env() {
     local salt
     salt=$(tr -dc 'A-Za-z0-9_-' </dev/urandom | head -c 8)
     local obs
     obs=$(sudo -u logsync -H podman run --rm --entrypoint rclone localhost/smb-s3-log-sync:latest obscure "$1")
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
   LOCK_FILE=/app/logs/.sync.lock
   LOG_DIR=/app/logs
   LOG_RETENTION_DAYS=30
   IDLE_ALERT_HOURS=24
   RCLONE_BINARY=rclone
   EC2_METADATA_DISABLED=true
   ```

   > **Notes:**
   > - Do **not** quote values in `.env` if systemd `EnvironmentFile=` will pass literal quotes, or verify `envinit` receives unquoted `<salt>+<obscured>`. Plain `KEY=value` lines without quotes work identically in both `systemd` and `podman --env-file`.
   > - Ensure `LOCK_FILE=/app/logs/.sync.lock` and `LOG_DIR=/app/logs` (or `./logs/.sync.lock` / `./logs` since `WORKDIR /app`).
   > - If using IAM/AWS CLI profile files instead of `AWS_ACCESS_KEY_ID`/`AWS_SECRET_ACCESS_KEY`, remove those two lines, place credentials in `/opt/smb-s3-log-sync/aws/`, set `chown -R logsync:logsync` / `chmod 0640`, and add `Volume=/opt/smb-s3-log-sync/aws:/tmp/.aws:ro,z` to `~logsync/.config/containers/systemd/smb-s3-log-sync.container`.

---

## 5. Configure `targets.yaml`

1. Copy the example config and set permissions for `logsync`:

   ```bash
   sudo cp /opt/smb-s3-log-sync-src/smb-s3-log-sync/config/targets.example.yaml \
     /opt/smb-s3-log-sync/config/targets.yaml
   sudo chown logsync:logsync /opt/smb-s3-log-sync/config/targets.yaml
   sudo chmod 0640 /opt/smb-s3-log-sync/config/targets.yaml
   ```

2. Generate `password_obscured` for each SMB machine password:

   ```bash
   sudo -u logsync -H podman run --rm --entrypoint rclone localhost/smb-s3-log-sync:latest obscure "SMB_PASSWORD"
   ```

   *(Note: `targets.yaml` uses raw `rclone obscure` output **without** an `8-char+` salt prefix.)*

3. Edit `/opt/smb-s3-log-sync/config/targets.yaml` and ensure every target has:
   - `name`: `^[A-Za-z0-9_-]{1,64}$` (may repeat once for `TOP` and once for `BOT`, never duplicated on the same `side`)
   - `plant_name`: mandatory non-empty string (no `/`, `\`, `.`, `..`, or control chars)
   - `bay_name`: mandatory non-empty string (no `/`, `\`, `.`, `..`, or control chars)
   - `side`: mandatory `"TOP"` or `"BOT"`
   - `domain`: AD domain name (failed auth trips global exit `20` circuit breaker) or `null` (local Windows user; failed auth quarantines that credential key, exiting `20` only if all enabled targets are quarantined)
   - `daily_append`: `true` requires `min_age: null`; `false` supports `min_age` (e.g. `"90s"`)
   - `rollover_window_min`: when `date_format` is set and `rollover_window_min > 0`, must satisfy `rollover_window_min * 60 >= polling_interval_sec + min_age + timeout_sec`
   - `timeout_sec > contimeout_sec`

---

## 6. Validate Configuration & Run Staging Dry-Run Before Enabling Service

Always pass `--userns=keep-id:uid=1000,gid=1000` on manual `podman run` commands so bind-mounted files in `/opt/smb-s3-log-sync/logs` remain owned by `logsync`.

1. **Validate config and `envinit` decryption (`exit 0` expected):**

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
   ```

2. **Run a single `--dry-run --once` pass:**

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
   ```

3. **Verify:**
   - All enabled `TOP/...` and `BOT/...` targets logged `status=ok` or `status=idle` (no `lockout` or `error`).
   - `/opt/smb-s3-log-sync/logs/runs/YYYY-MM-DD.jsonl` shows `dst:<S3_BUCKET>/<S3_PREFIX>/<side>/<target.name>/<smb_share>/...` with **no machine IP** in the destination URI and all secrets redacted.
   - `/opt/smb-s3-log-sync/logs/pending/` was **not** created during `--dry-run`.

4. **Run one live `--once` pass** (without `--dry-run`) and confirm:
   - Objects appear in S3 under `s3://<S3_BUCKET>/<S3_PREFIX>/<side>/<target.name>/<smb_share>/...`.
   - `/opt/smb-s3-log-sync/logs/pending/manifest.txt` has appended lines for each copied file (`<S3_PREFIX>/<side>/<target.name>/<smb_share>/.../<file>`).

---

## 7. Install & Enable Rootless `systemd` User Quadlet (`logsync`)

Because `systemctl --user` talks to `logsync`'s user D-Bus session, invoke it with `XDG_RUNTIME_DIR` and `DBUS_SESSION_BUS_ADDRESS` set (or from an SSH/login session directly as `logsync`):

```bash
LOGSYNC_UID=$(id -u logsync)
```

1. Install the rootless Quadlet unit into `~logsync/.config/containers/systemd/`:

   ```bash
   sudo -u logsync -H mkdir -p ~logsync/.config/containers/systemd
   sudo install -o logsync -g logsync -m 0644 \
     /opt/smb-s3-log-sync-src/smb-s3-log-sync/deploy/smb-s3-log-sync.rootless.container \
     ~logsync/.config/containers/systemd/smb-s3-log-sync.container
   ```

2. Verify Quadlet generates a valid `systemd --user` unit cleanly:

   ```bash
   sudo -u logsync -H /usr/lib/systemd/system-generators/podman-system-generator --user --dryrun
   sudo runuser -u logsync -- env \
     XDG_RUNTIME_DIR="/run/user/${LOGSYNC_UID}" \
     DBUS_SESSION_BUS_ADDRESS="unix:path=/run/user/${LOGSYNC_UID}/bus" \
     systemctl --user daemon-reload
   sudo runuser -u logsync -- env \
     XDG_RUNTIME_DIR="/run/user/${LOGSYNC_UID}" \
     DBUS_SESSION_BUS_ADDRESS="unix:path=/run/user/${LOGSYNC_UID}/bus" \
     systemctl --user cat smb-s3-log-sync.service
   ```

3. Start the user service and verify status & logs:

   ```bash
   sudo runuser -u logsync -- env \
     XDG_RUNTIME_DIR="/run/user/${LOGSYNC_UID}" \
     DBUS_SESSION_BUS_ADDRESS="unix:path=/run/user/${LOGSYNC_UID}/bus" \
     systemctl --user start smb-s3-log-sync.service

   sudo runuser -u logsync -- env \
     XDG_RUNTIME_DIR="/run/user/${LOGSYNC_UID}" \
     DBUS_SESSION_BUS_ADDRESS="unix:path=/run/user/${LOGSYNC_UID}/bus" \
     systemctl --user status smb-s3-log-sync.service --no-pager

   sudo -u logsync -H podman ps --filter name=smb-s3-log-sync
   sudo journalctl _UID="${LOGSYNC_UID}" -n 30 --no-pager
   ```

4. **Verify automatic startup on server reboot:**
   - Two mechanisms work together so the rootless container starts unattended on reboot:
     1. `sudo loginctl enable-linger logsync` starts `user@${LOGSYNC_UID}.service` (`systemd --user` for `logsync`) at boot without requiring an SSH login.
     2. `deploy/smb-s3-log-sync.rootless.container` defines `[Install]` `WantedBy=default.target`, so Quadlet wires `/run/user/${LOGSYNC_UID}/systemd/generator/default.target.wants/smb-s3-log-sync.service` automatically.
   - Confirm both before rebooting:

     ```bash
     loginctl show-user logsync -p Linger                                  # Expected: Linger=yes
     sudo runuser -u logsync -- env \
       XDG_RUNTIME_DIR="/run/user/${LOGSYNC_UID}" \
       DBUS_SESSION_BUS_ADDRESS="unix:path=/run/user/${LOGSYNC_UID}/bus" \
       systemctl --user is-enabled smb-s3-log-sync.service                 # Expected: generated
     ls -l "/run/user/${LOGSYNC_UID}/systemd/generator/default.target.wants/smb-s3-log-sync.service"
     ```

   - Ensure `cron` and `chrony` are also enabled at boot:

     ```bash
     sudo systemctl enable --now cron chrony
     ```

   - **Test an actual server reboot** (`sudo reboot`) and after it comes back up (without manually starting the service or logging in as `logsync`), confirm:

     ```bash
     LOGSYNC_UID=$(id -u logsync)
     sudo runuser -u logsync -- env \
       XDG_RUNTIME_DIR="/run/user/${LOGSYNC_UID}" \
       DBUS_SESSION_BUS_ADDRESS="unix:path=/run/user/${LOGSYNC_UID}/bus" \
       systemctl --user status smb-s3-log-sync.service --no-pager           # active (running)
     sudo -u logsync -H podman ps --filter name=smb-s3-log-sync             # Up ...
     cat /opt/smb-s3-log-sync/logs/heartbeat.log                            # fresh ts after boot
     ```

     *(If the server had an unclean power loss, the Linux kernel releases the old `flock` on `/opt/smb-s3-log-sync/logs/.sync.lock` automatically at reboot, so the container re-acquires the lock and starts cleanly.)*

---

## 8. Install Root-Run Host Healthcheck, Cron & Logrotate

Although the Podman container runs rootlessly as `logsync`, **the healthcheck bash script and cron job run as `root`**. `deploy/smb-s3-log-sync-healthcheck.sh` reads `/opt/smb-s3-log-sync/logs/heartbeat.log`, `/proc/<pid>`, and `/sys/fs/cgroup/.../cgroup.procs` as `root`, and uses `runuser -u "$PODMAN_USER"` (`PODMAN_USER=logsync` by default, with `XDG_RUNTIME_DIR` and `DBUS_SESSION_BUS_ADDRESS`) whenever calling `systemctl --user` or `podman`.

1. Install the healthcheck script and `/etc/cron.d` job as `root`:

   ```bash
   cd /opt/smb-s3-log-sync-src/smb-s3-log-sync
   sudo install -o root -g root -m 0750 deploy/smb-s3-log-sync-healthcheck.sh \
     /usr/local/sbin/smb-s3-log-sync-healthcheck.sh
   sudo install -o root -g root -m 0644 deploy/smb-s3-log-sync-healthcheck.cron \
     /etc/cron.d/smb-s3-log-sync-healthcheck
   sudo touch /var/log/smb-s3-log-sync-healthcheck.log
   sudo chown root:adm /var/log/smb-s3-log-sync-healthcheck.log 2>/dev/null || sudo chown root:root /var/log/smb-s3-log-sync-healthcheck.log
   sudo chmod 0640 /var/log/smb-s3-log-sync-healthcheck.log
   ```

2. Configure `logrotate` for `/var/log/smb-s3-log-sync-healthcheck.log` at `/etc/logrotate.d/smb-s3-log-sync-healthcheck`:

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

3. Verify heartbeat and root-run healthcheck immediately:

   ```bash
   cat /opt/smb-s3-log-sync/logs/heartbeat.log
   sudo /usr/local/sbin/smb-s3-log-sync-healthcheck.sh
   sudo cat /run/smb-s3-log-sync-healthcheck/fail_count   # Expected: 0
   sudo journalctl -u cron -n 20 --no-pager
   ```

   *(If you ever deploy in a rootful Podman setup instead, override `PODMAN_USER=""` before calling the script or inside `/etc/cron.d/smb-s3-log-sync-healthcheck`.)*

---

## 9. External Post-Processor & Alerting Integration

- **Pending copy manifest (`/opt/smb-s3-log-sync/logs/pending/manifest.txt`):**
  - Before each live `rclone copy`, `log_sync` writes and `fsync`s a private WAL marker in `/opt/smb-s3-log-sync/logs/inflight/`, then deletes it only after `manifest.txt` is appended and `fsync`ed.
  - After each live `rclone copy` that transfers 1+ files, `log_sync` appends each copied file's S3 key (`<S3_PREFIX>/<side>/<target.name>/<smb_share>[/<smb_subpath>][/<date_subpath>]/<file>`) to `/opt/smb-s3-log-sync/logs/pending/manifest.txt`. If a previous run was `SIGKILL`ed or lost power mid-transfer, startup recovery promotes any leftover `logs/inflight/` marker to a `RESCAN <prefix>` line in `manifest.txt`.
  - Keep `logs/inflight/` private to `log_sync`, ensure your external post-processor runs with access to `/opt/smb-s3-log-sync/logs/pending/manifest.txt` (or as `logsync` / group-readable), handles `RESCAN <prefix>` lines, and consumes/rotates `manifest.txt` safely so it does not grow unboundedly.
- **Lockout / Fatal Exit Alerts (`RestartPreventExitStatus=10 11 12 20`):**
  - When `smb-s3-log-sync.service` exits `20` (AD lockout or all local targets quarantined), `systemd --user` intentionally stops the service instead of restarting it.
  - Attach a user-unit `OnFailure=` alert drop-in in `~logsync/.config/systemd/user/smb-s3-log-sync.service.d/alert.conf` (and/or monitor `CRITICAL` lines in `/var/log/smb-s3-log-sync-healthcheck.log` and `systemctl --user is-failed smb-s3-log-sync.service`) so operators are notified immediately.

---

## 10. Day-2 Operations: Upgrades & Config Changes

```bash
LOGSYNC_UID=$(id -u logsync)
```

1. **Updating `targets.yaml` or `.env`:**

   ```bash
   # Validate new config against the currently built rootless image without touching the running container
   sudo -u logsync -H podman run --rm \
     --userns=keep-id:uid=1000,gid=1000 \
     --env-file /opt/smb-s3-log-sync/.env \
     --read-only --tmpfs /tmp:rw,noexec,nosuid,size=64m \
     --cap-drop=ALL --security-opt=no-new-privileges:true \
     -v /opt/smb-s3-log-sync/config:/app/config:ro,z \
     -v /opt/smb-s3-log-sync/logs:/app/logs:rw,z \
     localhost/smb-s3-log-sync:latest \
     --config /app/config/targets.yaml --validate-only

   # Restart cleanly (SIGTERM -> 15s grace -> fresh rootless container)
   sudo runuser -u logsync -- env \
     XDG_RUNTIME_DIR="/run/user/${LOGSYNC_UID}" \
     DBUS_SESSION_BUS_ADDRESS="unix:path=/run/user/${LOGSYNC_UID}/bus" \
     systemctl --user restart smb-s3-log-sync.service
   ```

2. **Updating container image:**

   ```bash
   sudo -u logsync -H bash -c '
     cd /opt/smb-s3-log-sync-src/smb-s3-log-sync && \
     podman build -f Containerfile -t localhost/smb-s3-log-sync:latest .
   '
   sudo runuser -u logsync -- env \
     XDG_RUNTIME_DIR="/run/user/${LOGSYNC_UID}" \
     DBUS_SESSION_BUS_ADDRESS="unix:path=/run/user/${LOGSYNC_UID}/bus" \
     systemctl --user restart smb-s3-log-sync.service
   ```

3. **Useful diagnostic commands:**
   - Live container stdout/stderr: `sudo journalctl _UID="${LOGSYNC_UID}" -f` (or as `logsync`: `journalctl --user -u smb-s3-log-sync.service -f`)
   - Audit logs: `tail -f /opt/smb-s3-log-sync/logs/runs/$(date -u +%F).jsonl`
   - Heartbeat state: `cat /opt/smb-s3-log-sync/logs/heartbeat.log`
   - Healthcheck history: `tail -n 50 /var/log/smb-s3-log-sync-healthcheck.log`
