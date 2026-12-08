# =============================================================================
# Production-grade Dockerfile for AgentFlow with uv-managed dependencies
# =============================================================================

FROM python:3.11-slim-trixie AS base

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_DEFAULT_TIMEOUT=100 \
    DEBIAN_FRONTEND=noninteractive \
    DENO_TLS_CA_STORE=system \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PROJECT_ENVIRONMENT=/opt/venv \
    VIRTUAL_ENV=/opt/venv \
    PATH="/opt/venv/bin:$PATH"

# Runtime system packages only: curl serves the container/ECS health checks,
# ffmpeg the audio tooling, LibreOffice + fonts + tesseract the slide-deck
# render/OCR path. `upgrade` pulls the Debian security updates the upstream
# python image has not been rebuilt with yet.
RUN apt-get update && apt-get upgrade -y --no-install-recommends \
    && apt-get install -y --no-install-recommends \
    ca-certificates \
    curl \
    ffmpeg \
    libreoffice-impress \
    libpango-1.0-0 \
    libpangoft2-1.0-0 \
    libharfbuzz-subset0 \
    fonts-liberation \
    fonts-crosextra-carlito \
    tesseract-ocr \
    tesseract-ocr-eng \
    && dpkg --compare-versions "$(dpkg-query -W -f='${Version}' ca-certificates)" ge 20250419+deb13u1 \
    && rm -rf /var/lib/apt/lists/* \
    && apt-get clean

# uv stays in the runtime: the composed extensions image runs `uv sync` on top
# of the production target.
COPY --from=ghcr.io/astral-sh/uv:0.13.4 /uv /uvx /bin/

# Bootstrap pip through the patched verifier, including the system Python.
RUN uv pip install --python /usr/local/bin/python "pip==26.2.2"

WORKDIR /app

# Compilers and headers exist only in the dependency-build stages, so the
# production and development images carry no toolchain or linux-libc-dev.
FROM base AS build

RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential \
    libffi-dev \
    libssl-dev \
    && rm -rf /var/lib/apt/lists/* \
    && apt-get clean

COPY pyproject.toml uv.lock .python-version ./

FROM denoland/deno:2.8.3 AS sandbox-builder

# Deno otherwise uses its independent, bundled Mozilla CA store.
COPY --from=base /etc/ssl/certs/ca-certificates.crt /etc/ssl/certs/ca-certificates.crt
ENV DENO_TLS_CA_STORE=system

WORKDIR /build
COPY sandbox/agentflow-sandbox/ ./
RUN deno cache main.ts \
    && deno bundle -o main.bundle.js main.ts \
    && deno compile --allow-read --deny-net --output /build/agentflow-sandbox-smoke main.ts

# Pinned Pyodide runtime plus the numpy/pandas wheels for the Python analysis
# sandbox; every file is checked against sandbox/pyodide/assets.json.
FROM base AS pyodide-assets

COPY sandbox/pyodide/assets.json sandbox/pyodide/assets.json
COPY scripts/fetch_pyodide_assets.py scripts/fetch_pyodide_assets.py
RUN python -I scripts/fetch_pyodide_assets.py /build/pyodide

FROM build AS production-dependencies

RUN uv sync --locked --no-default-groups --extra brand --extra datadog --no-install-project

FROM build AS development-dependencies

RUN uv sync --locked --no-install-project

FROM base AS production

ENV LOG_LEVEL=INFO \
    PYTHONPATH=/app \
    HOST=0.0.0.0 \
    PORT=8000 \
    DD_SERVICE=agentflow \
    DD_VERSION=unknown \
    DD_RUNTIME_METRICS_ENABLED=true \
    DD_TRACE_ENABLED=false \
    DD_SITE=datadoghq.com \
    DD_TRACE_OPENAI_AGENTS_ENABLED=false \
    UV_NO_DEV=1 \
    HF_HOME=/opt/agentflow/hf-cache

RUN groupadd --gid 1000 agentflow \
    && useradd --uid 1000 --gid agentflow --shell /bin/bash --create-home agentflow

COPY --from=production-dependencies /opt/venv /opt/venv
COPY --from=denoland/deno:bin-2.8.3 /deno /opt/agentflow/bin/deno
COPY --from=sandbox-builder /build/main.bundle.js /opt/agentflow/runner/main.bundle.js
COPY --from=pyodide-assets /build/pyodide /opt/agentflow/pyodide
COPY --chown=agentflow:agentflow . .

# Bake the pinned semantic-chunking boundary model into the image so runtime
# containers never download it (chunking.py resolves the snapshot cache-first).
RUN python scripts/prefetch_semantic_model.py \
    && chown -R agentflow:agentflow /opt/agentflow/hf-cache

RUN mkdir -p /app/uploads/knowledge_bases \
    && mkdir -p /app/uploads/attachments \
    && mkdir -p /app/logs \
    && chown -R agentflow:agentflow /app

ENV LITELLM_LOCAL_MODEL_COST_MAP=True

USER agentflow

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=30s --start-period=5s --retries=3 \
    CMD curl -f http://localhost:8000/health || exit 1

# Run directly from the built virtualenv. Using `uv run` here would try to
# install the local project at container startup, which fails for the non-root
# runtime user because /opt/venv is intentionally not writable.
CMD ["ddtrace-run", "python", "-m", "uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1", "--log-config", "config/uvicorn_logging.json"]

FROM base AS development

ENV LOG_LEVEL=DEBUG \
    PYTHONPATH=/app \
    HOST=0.0.0.0 \
    PORT=8000 \
    HF_HOME=/opt/agentflow/hf-cache

RUN groupadd --gid 1000 agentflow \
    && useradd --uid 1000 --gid agentflow --shell /bin/bash --create-home agentflow

COPY --from=development-dependencies /opt/venv /opt/venv
COPY --chown=agentflow:agentflow . .

RUN python scripts/prefetch_semantic_model.py \
    && chown -R agentflow:agentflow /opt/agentflow/hf-cache

RUN mkdir -p /app/uploads/knowledge_bases \
    && mkdir -p /app/uploads/attachments \
    && mkdir -p /app/logs \
    && chown -R agentflow:agentflow /app

ENV LITELLM_LOCAL_MODEL_COST_MAP=True

USER agentflow

CMD ["python", "-m", "uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000", "--reload", "--log-config", "config/uvicorn_logging.json"]
