Run all commands below from inside [smb-s3-log-sync](file:///mnt/windows/techstax/codebases/rclone-smb-stripped/final-repo/smb-s3-log-sync).

### 0. One-Time Setup (Both Modes)

1. Copy [.env.example](file:///mnt/windows/techstax/codebases/rclone-smb-stripped/final-repo/smb-s3-log-sync/.env.example) to `.env` and fill in `S3_BUCKET`, `S3_PREFIX`, `S3_REGION`, global daemon settings (`TIMEZONE`, `SYNC_MAX_AGE`, `MAX_CONCURRENT_TARGETS`, `MAX_CONCURRENT_PER_IP`, etc.), and either your AWS keys or leave them out to use AWS CLI credentials (`~/.aws/credentials` / `~/.aws/config`), then `chmod 600 .env`.
2. Copy [targets.example.yaml](file:///mnt/windows/techstax/codebases/rclone-smb-stripped/final-repo/smb-s3-log-sync/config/targets.example.yaml) to `config/targets.yaml` and configure your SMB targets, including each target's `password_obscured` generated via `rclone obscure "<password>"` (`chmod 600 config/targets.yaml`).
3. Ensure `logs/` exists (`mkdir -p logs`).

---

### 1. Without Podman (Local `.venv` + `bin/envinit` + System `rclone`)

> Requires `rclone` on `PATH` (or `RCLONE_BINARY` set in `.env`). Default `LOCK_FILE=./logs/.sync.lock` and `LOG_DIR=./logs` work both locally and inside Podman (`WORKDIR /app`).

- **Validate config & `rclone` only:**

  ```bash
  bin/envinit --env-file .env .venv/bin/python -m log_sync.main --config config/targets.yaml --validate-only
  ```

- **With `--dry-run` (single pass, no files uploaded):**

  ```bash
  bin/envinit --env-file .env .venv/bin/python -m log_sync.main --config config/targets.yaml --dry-run --once
  ```

- **With `--dry-run` (continuous 24x7 polling loop):**

  ```bash
  bin/envinit --env-file .env .venv/bin/python -m log_sync.main --config config/targets.yaml --dry-run
  ```

- **Without `--dry-run` (live single pass):**

  ```bash
  bin/envinit --env-file .env .venv/bin/python -m log_sync.main --config config/targets.yaml --once
  ```

- **Without `--dry-run` (live 24x7 daemon):**

  ```bash
  bin/envinit --env-file .env .venv/bin/python -m log_sync.main --config config/targets.yaml
  ```

- **Manual post-outage backfill (live one-shot with wider `--max-age-override`):**

  ```bash
  bin/envinit --env-file .env .venv/bin/python -m log_sync.main --config config/targets.yaml --once --max-age-override 72h
  ```

---

### 2. With Podman (Rootless CLI / `compose.yaml` / Quadlets)

First build the production image from [Containerfile](file:///mnt/windows/techstax/codebases/rclone-smb-stripped/final-repo/smb-s3-log-sync/Containerfile):

```bash
podman build -f Containerfile -t localhost/smb-s3-log-sync:latest .
```

#### Option A: Direct `podman run`

- **Validate config & `rclone` only:**

  ```bash
  podman run --rm \
    --env-file .env \
    --userns=keep-id:uid=1000,gid=1000 \
    --read-only --tmpfs /tmp:rw,noexec,nosuid,size=64m \
    --cap-drop=ALL --security-opt=no-new-privileges:true \
    -v ./config:/app/config:ro,z \
    -v ./logs:/app/logs:rw,z \
    localhost/smb-s3-log-sync:latest \
    --config /app/config/targets.yaml --validate-only
  ```

  > **Using AWS CLI credentials with Podman:** if `AWS_ACCESS_KEY_ID` / `AWS_SECRET_ACCESS_KEY` are omitted from `.env`, add `-v ~/.aws:/tmp/.aws:ro,z` to the `podman run` flags (or uncomment it in `compose.yaml`) so the container can read your host AWS CLI credentials.

- **With `--dry-run` (single pass):**

  ```bash
  podman run --rm \
    --env-file .env \
    --userns=keep-id:uid=1000,gid=1000 \
    --read-only --tmpfs /tmp:rw,noexec,nosuid,size=64m \
    --cap-drop=ALL --security-opt=no-new-privileges:true \
    -v ./config:/app/config:ro,z \
    -v ./logs:/app/logs:rw,z \
    localhost/smb-s3-log-sync:latest \
    --config /app/config/targets.yaml --dry-run --once
  ```

- **With `--dry-run` (continuous polling):** omit `--once` above (pass `--config /app/config/targets.yaml --dry-run`).
- **Without `--dry-run` (live single pass):**

  ```bash
  podman run --rm \
    --env-file .env \
    --userns=keep-id:uid=1000,gid=1000 \
    --read-only --tmpfs /tmp:rw,noexec,nosuid,size=64m \
    --cap-drop=ALL --security-opt=no-new-privileges:true \
    -v ./config:/app/config:ro,z \
    -v ./logs:/app/logs:rw,z \
    localhost/smb-s3-log-sync:latest \
    --config /app/config/targets.yaml --once
  ```

- **Without `--dry-run` (live detached 24x7 container):**

  ```bash
  podman run -d --name smb-s3-log-sync \
    --env-file .env \
    --userns=keep-id:uid=1000,gid=1000 \
    --read-only --tmpfs /tmp:rw,noexec,nosuid,size=64m \
    --cap-drop=ALL --security-opt=no-new-privileges:true \
    -v ./config:/app/config:ro,z \
    -v ./logs:/app/logs:rw,z \
    --stop-signal=SIGTERM --stop-timeout=15 \
    localhost/smb-s3-log-sync:latest \
    --config /app/config/targets.yaml
  ```

  Stop cleanly with `podman stop -t 15 smb-s3-log-sync`.

#### Option B: `podman compose` ([compose.yaml](file:///mnt/windows/techstax/codebases/rclone-smb-stripped/final-repo/smb-s3-log-sync/compose.yaml))

- **With `--dry-run` (one-shot):**

  ```bash
  podman compose run --rm log-sync --config /app/config/targets.yaml --dry-run --once
  ```

- **Without `--dry-run` (live daemon):**

  ```bash
  podman compose up -d
  ```

#### Option C: Production `systemd` Quadlet (24x7 Auto-Restart)

- **Rootless:** install [smb-s3-log-sync.rootless.container](file:///mnt/windows/techstax/codebases/rclone-smb-stripped/final-repo/smb-s3-log-sync/deploy/smb-s3-log-sync.rootless.container) to `~/.config/containers/systemd/smb-s3-log-sync.container` (with `sudo loginctl enable-linger <user>`).
- **Rootful:** install [smb-s3-log-sync.rootful.container](file:///mnt/windows/techstax/codebases/rclone-smb-stripped/final-repo/smb-s3-log-sync/deploy/smb-s3-log-sync.rootful.container) to `/etc/containers/systemd/smb-s3-log-sync.container` (with `/opt/smb-s3-log-sync/logs` owned by `1000:1000`).
- To test a Quadlet in dry-run mode temporarily, append `--dry-run` to its `Exec=` line, run `daemon-reload`, and remove `--dry-run` before going live.

#### Option D: Native `systemd` Service & Host-Side Heartbeat Health Check

Install [smb-s3-log-sync.service](file:///mnt/windows/techstax/codebases/rclone-smb-stripped/final-repo/smb-s3-log-sync/deploy/smb-s3-log-sync.service) (substituting resolved numeric UID/GID from `getent passwd <user>` for numeric usernames such as `4515283`, see [ubuntu-deploy-guide.md](file:///mnt/windows/techstax/codebases/rclone-smb-stripped/final-repo/smb-s3-log-sync/ubuntu-deploy-guide.md)) to `/etc/systemd/system/smb-s3-log-sync.service`.

The daemon writes `<LOG_DIR>/heartbeat.log` (`ts`, `overdue_at`, `audit_ok`, `active_workers`) every 10s. Install [smb-s3-log-sync-healthcheck.sh](file:///mnt/windows/techstax/codebases/rclone-smb-stripped/final-repo/smb-s3-log-sync/deploy/smb-s3-log-sync-healthcheck.sh) and [smb-s3-log-sync-healthcheck.cron](file:///mnt/windows/techstax/codebases/rclone-smb-stripped/final-repo/smb-s3-log-sync/deploy/smb-s3-log-sync-healthcheck.cron) as `root` to detect hung schedulers, stopped processes, overdue workers, audit write/rotation failures, and zombie `rclone` processes:

```bash
sudo install -o root -g root -m 0750 deploy/smb-s3-log-sync-healthcheck.sh /usr/local/sbin/smb-s3-log-sync-healthcheck.sh
sudo install -o root -g root -m 0644 deploy/smb-s3-log-sync-healthcheck.cron /etc/cron.d/smb-s3-log-sync-healthcheck
sudo touch /var/log/smb-s3-log-sync-healthcheck.log && sudo chmod 0640 /var/log/smb-s3-log-sync-healthcheck.log
```

Verify the heartbeat file (`cat /opt/smb-s3-log-sync/logs/heartbeat.log`), run `sudo /usr/local/sbin/smb-s3-log-sync-healthcheck.sh` (`fail_count` in `/run/smb-s3-log-sync-healthcheck/fail_count` should stay `0`), and confirm cron execution via `sudo journalctl -u cron -n 20 --no-pager`.
