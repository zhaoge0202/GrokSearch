FROM python:3.12-slim AS builder

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /build
COPY pyproject.toml README.md ./
COPY src ./src

RUN python -m venv /opt/venv \
    && /opt/venv/bin/pip install --upgrade pip \
    && /opt/venv/bin/pip install ".[http]"

FROM python:3.12-slim AS runtime

ENV PATH="/opt/venv/bin:$PATH" \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    MCP_TRANSPORT=streamable-http \
    MCP_HOST=0.0.0.0 \
    MCP_PORT=8000 \
    GROK_ENABLE_ADMIN_TOOLS=false \
    GROK_LOG_DIR=/data/logs \
    GROK_FETCH_RAW_DIR=/data/raw \
    GROK_RESEARCH_DB=/data/research.db

RUN groupadd --system app && useradd --system --gid app --create-home app \
    && mkdir -p /data/logs /data/raw && chown -R app:app /data

COPY --from=builder /opt/venv /opt/venv

USER app
WORKDIR /home/app

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import os, urllib.request; urllib.request.urlopen(f'http://127.0.0.1:{os.getenv(\"MCP_PORT\", \"8000\")}/health', timeout=3)" || exit 1

ENTRYPOINT ["grok-search"]
