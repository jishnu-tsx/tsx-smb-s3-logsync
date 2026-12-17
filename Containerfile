# Stage 1: Official static rclone binary (v1.76.1)
FROM docker.io/rclone/rclone:1.76.1 AS rclone-bin
# Copy static envinit wrapper binary (reveals <8-char-salt>+<obscured> env vars in-place on startup)
COPY --chmod=755 bin/envinit /usr/local/bin/envinit

# Stage 2: Official Mike Farah yq v4 binary
FROM docker.io/mikefarah/yq:4 AS yq-bin

# Stage 3: Minimal Python 3.11 runtime
FROM docker.io/library/python:3.11-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    HOME=/tmp \
    XDG_CACHE_HOME=/tmp/rclone-cache \
    XDG_CONFIG_HOME=/tmp/rclone-config \
    RCLONE_TEMP_DIR=/tmp

RUN apt-get update && \
    apt-get install -y --no-install-recommends \
    ca-certificates \
    curl \
    gzip \
    tzdata \
    tini \
    unzip && \
    arch=$(uname -m) && \
    curl -fsSL "https://awscli.amazonaws.com/awscli-exe-linux-${arch}.zip" -o /tmp/awscliv2.zip && \
    unzip -q /tmp/awscliv2.zip -d /tmp && \
    /tmp/aws/install && \
    rm -rf /tmp/aws /tmp/awscliv2.zip && \
    apt-get purge -y --auto-remove curl unzip && \
    rm -rf /var/lib/apt/lists/*

COPY --from=rclone-bin /usr/local/bin/rclone /usr/local/bin/rclone
COPY --from=rclone-bin /usr/local/bin/envinit /usr/local/bin/envinit
COPY --from=yq-bin /usr/bin/yq /usr/local/bin/yq
RUN rclone --version && aws --version && yq --version && /usr/local/bin/envinit true

RUN groupadd --gid 1000 appuser && \
    useradd --uid 1000 --gid 1000 --create-home --shell /usr/sbin/nologin appuser && \
    mkdir -p /app/config /app/logs && \
    chown -R 1000:1000 /app

WORKDIR /app

COPY pyproject.toml ./
COPY src ./src
RUN pip install --no-cache-dir . && \
    chmod +x /app/src/log_sync/post-process-s3.sh && \
    find /usr/local/lib -path '*/log_sync/post-process-s3.sh' -exec chmod +x {} + && \
    chown -R 1000:1000 /app

USER 1000:1000

VOLUME ["/app/logs"]

ENTRYPOINT ["/usr/bin/tini", "--", "/usr/local/bin/envinit", "python", "-m", "log_sync.main"]
CMD ["--config", "/app/config/targets.yaml"]
