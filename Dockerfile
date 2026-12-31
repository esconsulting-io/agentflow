# syntax=docker/dockerfile:1.19
# =============================================================================
# Production-grade Dockerfile for AgentFlow with uv-managed dependencies
# =============================================================================

FROM node:24-bookworm-slim AS presentation
WORKDIR /opt/presentation-engine
COPY presentation-engine/package*.json ./
RUN npm ci --ignore-scripts --omit=dev
COPY web/patches/@openpresentation__opf-pptx@0.40.0.patch /tmp/fonts.patch
RUN apt-get update && apt-get install -y --no-install-recommends patch \
    && patch --batch --forward -d node_modules/@openpresentation/opf-pptx -p1 < /tmp/fonts.patch
COPY presentation-engine/run.mjs presentation-engine/tabler-icons.svg presentation-engine/TABLER-LICENSE.txt ./

FROM python:3.11-slim-trixie AS base
COPY --from=presentation /usr/local/bin/node /usr/local/bin/node
COPY --from=presentation /opt/presentation-engine /opt/presentation-engine
ENV AGENTFLOW_PRESENTATION_ENGINE=/opt/presentation-engine

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_DEFAULT_TIMEOUT=100 \
    DEBIAN_FRONTEND=noninteractive \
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
    libjavascriptcoregtk-6.0-1 \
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

# SugarBun runs customer JavaScript tools and the Pyodide runner behind
# python_analysis / python_stats. It is a private repository with no wheel on
# PyPI. Supply its source at the pinned commit as a named build context:
#   docker build --build-context sugarbun-source=<sugarbun checkout at the commit in agentflow_core/sandbox/sugarbun.ref> .
FROM scratch AS sugarbun-source

FROM debian:trixie-slim AS sugarbun-builder

RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential \
    ca-certificates \
    curl \
    libjavascriptcoregtk-6.0-dev \
    pkg-config \
    python3 \
    python3-venv \
    && rm -rf /var/lib/apt/lists/*
ENV RUSTUP_HOME=/opt/rustup \
    CARGO_HOME=/opt/cargo \
    PATH="/opt/cargo/bin:$PATH"
# The Rust toolchain exists only in this builder stage; the runtime images copy the built wheel.
# rustup-init is pinned and checked against its published SHA-256 before it runs.
# The source's rust-toolchain.toml lists clippy and rustfmt. Installing them here keeps rustup from adding them on
# first use, where concurrent cargo calls from maturin race on the same files.
ARG TARGETARCH
ARG RUSTUP_VERSION=1.28.2
ARG SUGARBUN_RUST_TOOLCHAIN=1.99.1
RUN set -eu; \
    case "${TARGETARCH}" in \
        amd64) target=x86_64-unknown-linux-gnu; sha256=20a06e644b0d9bd2fbdbfd52d42540bdde820ea7df86e92e533c073da0cdd43c ;; \
        arm64) target=aarch64-unknown-linux-gnu; sha256=e3853c5a252fca15252d07cb23a1bdd9377a8c6f3efa01531109281ae47f841c ;; \
        *) echo "Unsupported build architecture: ${TARGETARCH}" >&2; exit 1 ;; \
    esac; \
    curl -sSf -o /tmp/rustup-init "https://static.rust-lang.org/rustup/archive/${RUSTUP_VERSION}/${target}/rustup-init"; \
    echo "${sha256}  /tmp/rustup-init" | sha256sum -c -; \
    chmod +x /tmp/rustup-init; \
    /tmp/rustup-init -y --no-modify-path --profile minimal --default-toolchain "${SUGARBUN_RUST_TOOLCHAIN}" \
        --component clippy,rustfmt; \
    rm /tmp/rustup-init

WORKDIR /build/sugarbun
# Fresh checkouts have different reflogs and may contain checkout credentials.
# Key the wheel on the explicit revision and actual sources, including local edits.
COPY agentflow_core/sandbox/sugarbun.ref /build/sugarbun.ref
COPY --from=sugarbun-source --exclude=.git / ./
RUN test -f bindings/python/pyproject.toml \
    || { echo "Missing SugarBun source: pass --build-context sugarbun-source=<checkout>" >&2; exit 1; }
# The checkout's rust-toolchain.toml must name the toolchain installed above, so the build compiles with it.
RUN grep -qx "channel = \"${SUGARBUN_RUST_TOOLCHAIN}\"" rust-toolchain.toml \
    || { echo "SugarBun rust-toolchain.toml does not pin ${SUGARBUN_RUST_TOOLCHAIN}" >&2; exit 1; }
ARG CARGO_BUILD_JOBS
RUN --mount=type=cache,id=cargo-registry-${TARGETARCH},target=/opt/cargo/registry \
    python3 -m venv /opt/maturin \
    && /opt/maturin/bin/pip install --no-cache-dir "maturin>=1.7,<2" \
    && PATH="/opt/maturin/bin:$PATH" scripts/build-wheel.sh --out /build/wheels

# Pinned Pyodide runtime plus the vendored standard library and numpy/pandas wheels for
# the Python analysis sandbox; every file is checked against agentflow_core/sandbox/pyodide/assets.json.
FROM base AS pyodide-assets

COPY agentflow_core/sandbox/pyodide/assets.json agentflow_core/sandbox/pyodide/assets.json
COPY agentflow_core/sandbox/pyodide/packages/*.whl agentflow_core/sandbox/pyodide/packages/*.zip agentflow_core/sandbox/pyodide/packages/
COPY agentflow_core/scripts/fetch_pyodide_assets.py agentflow_core/scripts/fetch_pyodide_assets.py
RUN python -I agentflow_core/scripts/fetch_pyodide_assets.py /build/pyodide

FROM build AS production-dependencies

ARG TARGETARCH
RUN --mount=type=cache,id=uv-${TARGETARCH},target=/root/.cache/uv \
    uv sync --locked --no-default-groups --extra brand --extra datadog --no-install-project

FROM build AS development-dependencies

ARG TARGETARCH
RUN --mount=type=cache,id=uv-${TARGETARCH},target=/root/.cache/uv \
    uv sync --locked --no-install-project

# Development and the Linux runner use the same locked model fetcher.
FROM development-dependencies AS development-model

ENV HF_HOME=/opt/agentflow/hf-cache PYTHONPATH=/app
COPY agentflow_core/scripts/prefetch_semantic_model.py agentflow_core/scripts/
COPY agentflow_core/knowledge/constants.py agentflow_core/knowledge/
RUN python -m agentflow_core.scripts.prefetch_semantic_model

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
COPY --from=pyodide-assets /build/pyodide /opt/agentflow/pyodide
COPY --from=sugarbun-builder /build/wheels /tmp/sugarbun-wheels
RUN uv pip install --python /opt/venv/bin/python --no-deps /tmp/sugarbun-wheels/*.whl \
    && rm -rf /tmp/sugarbun-wheels \
    && python -c "import sugarbun; print(sugarbun.info())"

# Bake the pinned semantic-chunking boundary model into the image so runtime
# containers never download it (chunking.py resolves the snapshot cache-first).
COPY agentflow_core/scripts/prefetch_semantic_model.py agentflow_core/scripts/
COPY agentflow_core/knowledge/constants.py agentflow_core/knowledge/
RUN python -m agentflow_core.scripts.prefetch_semantic_model \
    && chown -R agentflow:agentflow /opt/agentflow/hf-cache

RUN mkdir -p /app/uploads/knowledge_bases /app/uploads/attachments /app/logs \
    && chown -R agentflow:agentflow /app
COPY --chown=agentflow:agentflow . .

ENV LITELLM_LOCAL_MODEL_COST_MAP=True

USER agentflow

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=30s --start-period=5s --retries=3 \
    CMD curl -f http://localhost:8000/health || exit 1

# Run directly from the built virtualenv. Using `uv run` here would try to
# install the local project at container startup, which fails for the non-root
# runtime user because /opt/venv is intentionally not writable.
CMD ["ddtrace-run", "python", "-m", "uvicorn", "agentflow_core.main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1", "--log-config", "agentflow_core/config/uvicorn_logging.json"]

FROM base AS development

ENV LOG_LEVEL=DEBUG \
    PYTHONPATH=/app \
    HOST=0.0.0.0 \
    PORT=8000 \
    HF_HOME=/opt/agentflow/hf-cache

RUN groupadd --gid 1000 agentflow \
    && useradd --uid 1000 --gid agentflow --shell /bin/bash --create-home agentflow

COPY --from=development-dependencies /opt/venv /opt/venv
COPY --from=sugarbun-builder /build/wheels /tmp/sugarbun-wheels
RUN uv pip install --python /opt/venv/bin/python --no-deps /tmp/sugarbun-wheels/*.whl \
    && rm -rf /tmp/sugarbun-wheels

COPY --from=development-model --chown=agentflow:agentflow /opt/agentflow/hf-cache /opt/agentflow/hf-cache

RUN mkdir -p /app/uploads/knowledge_bases /app/uploads/attachments /app/logs \
    && chown -R agentflow:agentflow /app
COPY --chown=agentflow:agentflow . .

ENV LITELLM_LOCAL_MODEL_COST_MAP=True

USER agentflow

CMD ["python", "-m", "uvicorn", "agentflow_core.main:app", "--host", "0.0.0.0", "--port", "8000", "--reload", "--log-config", "agentflow_core/config/uvicorn_logging.json"]
