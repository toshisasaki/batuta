# Multi-stage production container for Batuta Control Plane & Autonomous Worker
FROM python:3.12-slim-bookworm AS builder

WORKDIR /build
RUN apt-get update && apt-get install -y --no-install-recommends git \
    && rm -rf /var/lib/apt/lists/*

COPY pyproject.toml README.md ./
COPY src ./src
COPY config ./config
COPY docker ./docker

RUN python -m venv /opt/batuta-venv \
    && /opt/batuta-venv/bin/pip install --no-cache-dir --upgrade pip \
    && /opt/batuta-venv/bin/pip install --no-cache-dir ".[postgres]"

FROM python:3.12-slim-bookworm AS runtime

ENV PATH="/opt/batuta-venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    BATUTA_NO_DOTENV=0

RUN apt-get update && apt-get install -y --no-install-recommends \
    git ca-certificates \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd -g 10001 batuta \
    && useradd -u 10001 -g batuta -m -s /bin/bash batuta \
    && mkdir -p /repo /data/.batuta \
    && chown -R batuta:batuta /repo /data

COPY --from=builder /opt/batuta-venv /opt/batuta-venv

WORKDIR /repo
USER batuta

EXPOSE 8765

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8765/healthz', timeout=3)" || exit 1

ENTRYPOINT ["batuta"]
CMD ["serve", "--host", "0.0.0.0", "--port", "8765", "--repo", "/repo", "--with-worker"]
