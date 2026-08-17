from __future__ import annotations

import json

import pytest
from starlette.requests import Request

from app import asgi
from framework.database.errors import DatabaseBusyError


@pytest.mark.asyncio
async def test_database_busy_maps_to_retryable_503_with_retry_after(monkeypatch) -> None:
    monkeypatch.setenv("AGENTFLOW_STRUCTURED_ERRORS", "true")
    asgi._structured_errors_enabled.cache_clear()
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
