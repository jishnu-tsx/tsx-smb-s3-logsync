# Stage 1: Official static rclone binary (v1.76.1)
FROM docker.io/rclone/rclone:1.76.1 AS rclone-bin

# Stage 2: Minimal Python 3.11 runtime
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
        tzdata \
        tini && \
    rm -rf /var/lib/apt/lists/*

COPY --from=rclone-bin /usr/local/bin/rclone /usr/local/bin/rclone
RUN rclone --version

RUN groupadd --gid 1000 appuser && \
    useradd --uid 1000 --gid 1000 --create-home --shell /usr/sbin/nologin appuser && \
    mkdir -p /app/config /app/logs && \
    chown -R 1000:1000 /app

WORKDIR /app

COPY pyproject.toml ./
COPY src ./src
RUN pip install --no-cache-dir . && \
    chown -R 1000:1000 /app

USER 1000:1000

VOLUME ["/app/logs"]

ENTRYPOINT ["/usr/bin/tini", "--", "python", "-m", "log_sync.main"]
CMD ["--config", "/app/config/targets.yaml"]
