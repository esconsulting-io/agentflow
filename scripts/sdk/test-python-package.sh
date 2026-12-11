#!/usr/bin/env bash
set -euo pipefail
artifacts=$1
version=$(python3 -c 'import tomllib; print(tomllib.load(open("packages/sdk-python/pyproject.toml", "rb"))["project"]["version"])')
tests="$PWD/packages/sdk-python/tests/unit/test_generated_client.py"
consumer=$(mktemp -d)
trap 'rm -rf "$consumer"' EXIT
cd "$consumer"
uv venv --python 3.11 .venv
uv pip install --python .venv/bin/python "$artifacts/agentflow-$version-py3-none-any.whl"
.venv/bin/python "$tests"
.venv/bin/python - <<'PY'
import asyncio
import httpx2
from agentflow import Client, AsyncClient

def respond(request):
    assert (request.method, request.url.path) == ("GET", "/api/v1/agents")
    return httpx2.Response(200, json=[])

with httpx2.Client(transport=httpx2.MockTransport(respond)) as transport:
    with Client(http_client=transport, base_url="https://example.test", http_bearer="fixture") as client:
        assert client.agents.list_agents_api_v1_agents_get().root == []

async def verify_async():
    async with httpx2.AsyncClient(transport=httpx2.MockTransport(respond)) as transport:
        async with AsyncClient(http_client=transport, base_url="https://example.test", http_bearer="fixture") as client:
            assert (await client.agents.list_agents_api_v1_agents_get()).root == []

asyncio.run(verify_async())
PY
