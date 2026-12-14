# One bot per container. Build context: this directory.
#
#   docker build -t anarchy-bot-worker .
#
# Until the package is published (verify the name is available/owned by you first), install a wheel you
# built yourself:  COPY dist/*.whl /tmp/  and  RUN pip install /tmp/anarchy_bot_sdk-*.whl
FROM python:3.12-slim AS base

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

COPY requirements.txt .
RUN pip install -r requirements.txt

# A non-root user that owns only the data directory (the cursor database lives on a volume).
RUN useradd --system --uid 10001 --no-create-home --shell /usr/sbin/nologin bot \
    && mkdir -p /data \
    && chown bot:bot /data

COPY worker.py .

USER bot
VOLUME ["/data"]

# No open port is needed: the worker refreshes a file while it is polling; the check reads its age.
ENV HEALTH_FILE=/tmp/worker.healthy \
    CURSOR_DB=/data/anarchy-bot.sqlite3 \
    LOG_LEVEL=INFO \
    SHUTDOWN_TIMEOUT=25
HEALTHCHECK --interval=30s --timeout=5s --start-period=30s --retries=3 \
    CMD ["python", "worker.py", "--healthcheck"]

# Exec form: python is PID 1's child under `init: true`, so SIGTERM from `docker stop` reaches it and the
# worker shuts down gracefully (default stop grace period is 10 s; compose.yaml gives it 30 s).
ENTRYPOINT ["python", "worker.py"]
