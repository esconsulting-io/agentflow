from __future__ import annotations

import importlib

import pytest

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]


async def test_search_web_closes_pooled_perplexity_clients() -> None:
    search_web_module = importlib.import_module("tools.research.search_web")
    search_web_module._http_clients_by_loop.clear()

    client = search_web_module._get_perplexity_http_client()
    assert not client.is_closed
    assert search_web_module._http_clients_by_loop

    await search_web_module.close_perplexity_http_clients()

    assert client.is_closed
    assert not search_web_module._http_clients_by_loop
