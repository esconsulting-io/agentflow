"""Local capture endpoints for the agent-turn reasoning E2E suite.

``provider`` mode is a pass-through proxy in front of one LLM provider: it forwards every
request unchanged and appends the JSON request body (never headers) plus the response tail
to ``<capture_dir>/<name>.jsonl``. Point the server's provider base URL at it.

``trace`` mode stands in for the Datadog agent: it accepts msgpack ``/v0.4/traces``
payloads and LLMObs ``/evp_proxy`` JSON events and appends every span to
``<capture_dir>/spans.jsonl`` / ``<capture_dir>/llmobs.jsonl``. Run the server with
``DD_TRACE_ENABLED=true DD_TRACE_API_VERSION=v0.4 DD_TRACE_AGENT_URL=http://127.0.0.1:<port>``.

    uv run python tests/e2e/agents/reasoning_capture_proxy.py provider openai 48501 https://api.openai.com <dir>
    uv run python tests/e2e/agents/reasoning_capture_proxy.py trace datadog 48126 - <dir>
"""

from __future__ import annotations

import gzip
import json
import os
from pathlib import Path
import sys
import time
from typing import Any

from aiohttp import ClientSession, ClientTimeout, web
import msgpack

_HOP_HEADERS = {"host", "content-length", "transfer-encoding", "connection", "accept-encoding"}


def _append(path: Path, record: dict[str, Any]) -> None:
    with path.open("a") as handle:
        handle.write(json.dumps(record, default=str) + "\n")


def _provider_app(upstream: str, capture: Path) -> web.Application:
    async def handle(request: web.Request) -> web.StreamResponse:
        body = await request.read()
        record: dict[str, Any] = {"ts": time.time(), "method": request.method, "path": request.path_qs}
        record["body"] = json.loads(body) if body else None
        headers = {key: value for key, value in request.headers.items() if key.lower() not in _HOP_HEADERS}
        session: ClientSession = request.app["session"]
        async with session.request(request.method, upstream + request.path_qs, data=body, headers=headers) as up:
            response = web.StreamResponse(status=up.status)
            for key, value in up.headers.items():
                if key.lower() not in _HOP_HEADERS and key.lower() != "content-encoding":
                    response.headers[key] = value
            await response.prepare(request)
            tail = b""
            async for chunk in up.content.iter_any():
                await response.write(chunk)
                tail = (tail + chunk)[-2_000_000:]
            await response.write_eof()
        record["status"] = up.status
        record["response_tail"] = tail.decode("utf-8", "replace")
        _append(capture, record)
        return response

    app = web.Application(client_max_size=64 * 1024 * 1024)
    app.router.add_route("*", "/{tail:.*}", handle)

    async def start(app: web.Application) -> None:
        app["session"] = ClientSession(timeout=ClientTimeout(total=600), auto_decompress=True)

    async def stop(app: web.Application) -> None:
        await app["session"].close()

    app.on_startup.append(start)
    app.on_cleanup.append(stop)
    return app


def _trace_app(capture_dir: Path) -> web.Application:
    spans_path = capture_dir / "spans.jsonl"
    llmobs_path = capture_dir / "llmobs.jsonl"

    async def accept(_request: web.Request) -> web.Response:
        return web.json_response({})

    async def info(_request: web.Request) -> web.Response:
        return web.json_response({"version": "capture", "endpoints": ["/v0.4/traces", "/evp_proxy/v2/"]})

    async def traces(request: web.Request) -> web.Response:
        for trace in msgpack.unpackb(await request.read(), raw=False, strict_map_key=False):
            for span in trace:
                _append(
                    spans_path,
                    {
                        "name": span.get("name"),
                        "resource": span.get("resource"),
                        "meta": span.get("meta", {}),
                        "metrics": span.get("metrics", {}),
                    },
                )
        return web.json_response({"rate_by_service": {}})

    async def evp(request: web.Request) -> web.Response:
        body = await request.read()
        if request.headers.get("Content-Encoding") == "gzip":
            body = gzip.decompress(body)
        payload = json.loads(body)
        for event in payload if isinstance(payload, list) else [payload]:
            for span in event.get("spans", []):
                _append(llmobs_path, span)
        return web.json_response({})

    app = web.Application(client_max_size=64 * 1024 * 1024)
    app.router.add_get("/info", info)
    app.router.add_route("*", "/v0.4/traces", traces)
    app.router.add_route("*", "/evp_proxy/{tail:.*}", evp)
    app.router.add_route("*", "/{tail:.*}", accept)
    return app


def main() -> None:
    mode, name, port, upstream, capture_dir = sys.argv[1:6]
    os.umask(0o077)
    directory = Path(capture_dir)
    directory.mkdir(parents=True, exist_ok=True)
    app = _provider_app(upstream, directory / f"{name}.jsonl") if mode == "provider" else _trace_app(directory)
    web.run_app(app, host="127.0.0.1", port=int(port), print=None)


if __name__ == "__main__":
    main()
