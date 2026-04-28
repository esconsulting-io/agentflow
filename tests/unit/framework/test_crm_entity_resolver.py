import asyncio

import pytest

from framework.context.resolvers import crm

pytestmark = pytest.mark.unit


@pytest.mark.asyncio
async def test_crm_entity_resolver_bounds_parallel_graphql_calls(monkeypatch):
    active = 0
    max_seen = 0

    async def _fake_resolve_single(ref):
        nonlocal active, max_seen
        active += 1
        max_seen = max(max_seen, active)
        await asyncio.sleep(0.01)
        active -= 1
        return {"id": ref["id"]}

    monkeypatch.setattr(crm, "CRM_CONTEXT_RESOLVER_MAX_CONCURRENCY", 2)
    monkeypatch.setattr(crm, "_resolve_single", _fake_resolve_single)

    results = await crm.resolve_crm_entities([{"id": str(i)} for i in range(8)])

    assert len(results) == 8
    assert max_seen <= 2
