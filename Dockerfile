# =============================================================================
# Production-grade Dockerfile for AgentFlow Python Server
# Optimized for layer caching, security, and performance
# =============================================================================

# Multi-stage build for optimization
FROM python:3.11-slim as base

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
FROM base as dependencies

# Create non-root user for security
RUN groupadd --gid 1000 agentflow \
    && useradd --uid 1000 --gid agentflow --shell /bin/bash --create-home agentflow

# Set working directory
WORKDIR /app

# Copy requirements first for optimal layer caching
# This layer will only rebuild if requirements change
COPY config/requirements.txt ./config/
RUN pip install --upgrade pip setuptools wheel

# Install Python dependencies in separate layers for better caching
# Base dependencies (rarely change)
RUN pip install \
    fastapi>=0.109.0 \
    uvicorn[standard]>=0.27.0 \
    python-dotenv>=1.0.0 \
    pydantic>=2.6.0 \
    pydantic-settings>=2.0.0 \
    requests \
    httpx \
    aiohttp \
    python-multipart \
    tenacity>=8.2.3

# ML/AI dependencies (larger, change less frequently)
RUN pip install \
    torch \
    numpy \
    sentence-transformers \
    chromadb \
    faiss-cpu \
    rank-bm25

# Document processing dependencies
RUN pip install \
    beautifulsoup4>=4.0.0 \
    flashrank \
    langchain_text_splitters \
    pypdf \
    python-docx

# API and specialized dependencies
RUN pip install \
    openai>=1.12.0 \
    simple-salesforce==1.12.5

# Development and testing dependencies (if needed)
RUN pip install pytest

# Install any remaining requirements
RUN pip install -r config/requirements.txt

# =============================================================================
# Production stage
# =============================================================================
FROM base as production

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
    && mkdir -p /app/logs \
    && chown -R agentflow:agentflow /app

# Switch to non-root user for security
USER agentflow

# Expose port
EXPOSE 8000

# Health check
HEALTHCHECK --interval=30s --timeout=30s --start-period=5s --retries=3 \
    CMD curl -f http://localhost:8000/ || exit 1

# Set default environment variables (can be overridden)
ENV LOG_LEVEL=INFO \
    PYTHONPATH=/app \
    HOST=0.0.0.0 \
    PORT=8000

# Run the application
CMD ["python", "-m", "uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1"]

# =============================================================================
# Development stage (optional, for development use)
# =============================================================================
FROM dependencies as development

# Install development dependencies
RUN pip install \
    pytest-asyncio \
    pytest-mock \
    black \
    flake8 \
    mypy

# Copy application code
COPY --chown=agentflow:agentflow . .

# Create non-root user and switch
RUN groupadd --gid 1000 agentflow \
    && useradd --uid 1000 --gid agentflow --shell /bin/bash --create-home agentflow
USER agentflow

# Set working directory
WORKDIR /app

# Development command with hot reload
CMD ["python", "-m", "uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--reload"] 