# syntax=docker/dockerfile:1
ARG AGENTFLOW_IMAGE=agentflow:0.25.0

# Core runs from /app. Build its wheel for resolution only, outside the final image.
FROM ${AGENTFLOW_IMAGE} AS core-wheel
USER root
RUN uv build --wheel /app --out-dir /tmp/core-wheel --no-build-logs

FROM ${AGENTFLOW_IMAGE}
USER root
COPY pyproject.toml /extension/
COPY hello_extension/ /extension/hello_extension/

# Constrain resolution to the installed versions, including packages outside Core's lock.
# Use package metadata because freeze can refer to build-time wheels that no longer exist.
RUN --mount=from=core-wheel,source=/tmp/core-wheel,target=/tmp/core-wheel <<'SH'
set -eu
/opt/venv/bin/python - <<'PY'
from importlib.metadata import distributions
import json

pins = sorted(f"{dist.name}=={dist.version}" for dist in distributions())
with open("/extension/pyproject.toml", "a") as project:
    project.write("\n[tool.uv]\nconstraint-dependencies = " + json.dumps(pins) + "\n")
PY
uv sync --project /extension --no-cache --no-dev --no-editable --inexact --no-sources \
    --find-links /tmp/core-wheel --no-install-package agentflow-backend
SH

ENV AGENTFLOW_EXTENSION_MODULES=hello_extension.extension
USER agentflow
