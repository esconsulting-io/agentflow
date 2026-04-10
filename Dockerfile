# =============================================================================
# Production-grade Dockerfile for AgentFlow Python Server
# Optimized for layer caching, security, and performance
# =============================================================================

# Multi-stage build for optimization
FROM python:3.11-slim AS base

# Set environment variables for production
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_DEFAULT_TIMEOUT=100 \
    DEBIAN_FRONTEND=noninteractive

# Install system dependencies in a single layer
RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential \
    curl \
    git \
    libffi-dev \
    libssl-dev \
    && rm -rf /var/lib/apt/lists/* \
    && apt-get clean

# =============================================================================
# Dependencies stage - for layer caching optimization
# =============================================================================
FROM base AS dependencies
ARG UV_VERSION=0.11.3

# Create non-root user for security
RUN groupadd --gid 1000 agentflow \
    && useradd --uid 1000 --gid agentflow --shell /bin/bash --create-home agentflow

# Set working directory
WORKDIR /app

# Copy lockfiles first for optimal layer caching
# This layer will only rebuild if locked dependency definitions change
COPY requirements.lock requirements-dev.lock .
RUN pip install --upgrade pip setuptools wheel "uv==${UV_VERSION}"

# Install runtime Python dependencies from lockfile
RUN uv pip sync --system requirements.lock

# =============================================================================
# Production stage
# =============================================================================
FROM base AS production

# Create non-root user for security
RUN groupadd --gid 1000 agentflow \
    && useradd --uid 1000 --gid agentflow --shell /bin/bash --create-home agentflow

# Copy Python packages from dependencies stage
COPY --from=dependencies /usr/local/lib/python3.11/site-packages /usr/local/lib/python3.11/site-packages
COPY --from=dependencies /usr/local/bin /usr/local/bin

# Set working directory
WORKDIR /app

# Copy application code (do this after dependencies for better caching)
COPY --chown=agentflow:agentflow . .

# Create necessary directories
RUN mkdir -p /app/uploads/knowledge_bases \
    && mkdir -p /app/uploads/attachments \
    && mkdir -p /app/uploads/.cache/duckdb \
    && mkdir -p /app/logs \
    && chown -R agentflow:agentflow /app

# Switch to non-root user for security
USER agentflow

# Expose port
EXPOSE 8000

# Health check
HEALTHCHECK --interval=30s --timeout=30s --start-period=5s --retries=3 \
    CMD curl -f http://localhost:8000/health || exit 1

# Set default environment variables (can be overridden)
ENV LOG_LEVEL=INFO \
    PYTHONPATH=/app \
    HOST=0.0.0.0 \
    PORT=8000 \
    DUCKDB_PATH=/app/uploads/.cache/duckdb/agent_analysis.duckdb \
    DD_SERVICE=agentflow \
    DD_VERSION=unknown \
    DD_RUNTIME_METRICS_ENABLED=true \
    DD_TRACE_ENABLED=false \
    DD_SITE=datadoghq.com \
    DD_TRACE_OPENAI_AGENTS_ENABLED=false

# Run the application via ddtrace-run for APM instrumentation.
# ddtrace-run is a no-op when DD_TRACE_ENABLED is not set.
CMD ["ddtrace-run", "python", "-m", "uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1"]

# =============================================================================
# Development stage (optional, for development use)
# =============================================================================
FROM dependencies AS development

# Install development dependencies
RUN uv pip sync --system requirements.lock requirements-dev.lock

# Copy application code
COPY --chown=agentflow:agentflow . .

# Switch to non-root user (already created in dependencies stage)
USER agentflow

# Set working directory
WORKDIR /app

# Development command
CMD ["python", "-m", "uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000"]
