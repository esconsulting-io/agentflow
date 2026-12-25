from __future__ import annotations

import json

from starlette.requests import Request

from agentflow_core.app import asgi
from agentflow_core.database.errors import DatabaseBusyError


async def test_database_busy_maps_to_retryable_503_with_retry_after() -> None:
    request = Request({"type": "http", "method": "GET", "path": "/api/v1/test", "headers": []})

    response = await asgi.database_busy_error_handler(
        request,
        DatabaseBusyError(scope="tenant", retry_after_seconds=4),
    )
    payload = json.loads(response.body)

    assert response.status_code == 503
    assert response.headers["retry-after"] == "4"
    assert payload["code"] == "database_busy"
    assert payload["retryable"] is True
    assert payload["retry_after_seconds"] == 4
    assert payload["scope"] == "tenant"
