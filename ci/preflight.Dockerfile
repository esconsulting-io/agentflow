# Appended to the merged Dockerfile so the same pinned build stages supply both wheels.
FROM debian:trixie-slim AS scan
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates curl

# Export only the wheel and its runtime for the fresh amd64 installation probe.
FROM python:3.11-slim-trixie AS wheel
RUN apt-get update && apt-get install -y --no-install-recommends libjavascriptcoregtk-6.0-1 \
    && rm -rf /var/lib/apt/lists/*
COPY --from=ghcr.io/astral-sh/uv:0.13.4 /uv /bin/
ENV RUNNER_TEMP=/tmp TARGET_PYTHON=/tmp/check/bin/python
RUN python3 -m venv /tmp/check
COPY --from=sugarbun-builder /build/wheels /tmp/sugarbun-wheels

FROM development-dependencies AS checks
RUN apt-get update && apt-get install -y --no-install-recommends git iproute2 procps
COPY --from=redis:7 /usr/local/bin/redis-server /usr/local/bin/redis-cli /usr/local/bin/
ENV AGENTFLOW_TEST_REDIS_SERVER=/usr/local/bin/redis-server
COPY --from=sugarbun-builder /build/wheels /tmp/sugarbun-wheels
RUN uv pip install --no-deps /tmp/sugarbun-wheels/*.whl && python -m ensurepip \
    && git config --global --add safe.directory /app
# Seed the runner's private caches. make test-env still verifies the restored checkout's pins.
COPY --from=pyodide-assets /build/pyodide /root/.cache/agentflow-pyodide/assets
COPY --from=development-model /opt/agentflow/hf-cache /root/.cache/huggingface
