from __future__ import annotations

import importlib

import pytest

pytestmark = [pytest.mark.asyncio]


async def test_search_web_closes_pooled_web_search_clients() -> None:
    web_search_client = importlib.import_module("agentflow_core.integrations.web_search_client")
    web_search_client._http_clients.clients.clear()

    client = web_search_client.get_web_search_http_client()
    assert not client.is_closed
    assert web_search_client._http_clients.clients

    await web_search_client.close_web_search_http_clients()

    assert client.is_closed
    assert not web_search_client._http_clients.clients
