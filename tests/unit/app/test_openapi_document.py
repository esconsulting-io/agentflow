import asyncio
import threading

import httpx

from agentflow_core.app import asgi


async def test_api_keeps_serving_while_the_first_openapi_request_builds_the_document(monkeypatch):
    """Fails if the build runs on the event loop, where it stops every request and stream, or runs once per request."""
    started, finish = threading.Event(), threading.Event()
    document = {"openapi": "3.1.0", "paths": {}}
    builds = []

    def slow_build() -> dict:
        if asgi.app.openapi_schema is None:
            builds.append(threading.current_thread())
            started.set()
            finish.wait(timeout=10)  # on the event loop nothing could set it, and the build would end first
            asgi.app.openapi_schema = document
        return document

    monkeypatch.setattr(asgi.app, "openapi_schema", None)
    monkeypatch.setattr(asgi.app, "openapi", slow_build)
    transport = httpx.ASGITransport(app=asgi.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as client:
        requests = [asyncio.create_task(client.get("/openapi.json")) for _ in range(2)]
        assert await asyncio.to_thread(started.wait, 10)
        health = await client.get("/health")
        served_during_build = asgi.app.openapi_schema is None
        finish.set()
        responses = await asyncio.gather(*requests)

    assert health.status_code == 200
    assert served_during_build
    assert [response.json() for response in responses] == [document, document]
    assert len(builds) == 1
