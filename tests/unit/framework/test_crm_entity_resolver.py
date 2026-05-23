import asyncio

import pytest

from framework.context.resolvers import crm
from framework.exceptions import ToolError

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
        return {"id": ref["ref_id"]}

    monkeypatch.setattr(crm, "CRM_CONTEXT_RESOLVER_MAX_CONCURRENCY", 2)
    monkeypatch.setattr(crm, "_resolve_single", _fake_resolve_single)

    results = await crm.resolve_crm_entities(
        [{"ref_system": "crm", "ref_type": "account", "ref_id": str(i)} for i in range(8)]
    )

    assert len(results) == 8
    assert max_seen <= 2


def test_crm_entity_resolver_escapes_inner_context_attributes():
    account = crm._format_account_context({"accountId": 'acct"<1>', "accountName": 'Acme " <Co>'})
    contact = crm._format_contact_context({"id": 'contact"<1>', "firstName": 'Ada " <', "lastName": "Lovelace>"})
    opportunity = crm._format_opportunity_context({"id": 'opp"<1>', "name": 'Renewal " <2026>'})

    assert '<account_context id="acct&quot;&lt;1&gt;" name="Acme &quot; &lt;Co&gt;">' in account
    assert '<contact_context id="contact&quot;&lt;1&gt;" name="Ada &quot; &lt; Lovelace&gt;">' in contact
    assert '<opportunity_context id="opp&quot;&lt;1&gt;" name="Renewal &quot; &lt;2026&gt;">' in opportunity


@pytest.mark.asyncio
async def test_crm_entity_resolver_catches_graphql_tool_error(monkeypatch):
    async def _raise_tool_error(*_args, **_kwargs):
        raise ToolError("GraphQL client not available", tool_name="crm_entity_resolver")

    monkeypatch.setattr(crm, "execute_graphql", _raise_tool_error)

    result = await crm._resolve_single({"ref_system": "crm", "ref_type": "account", "ref_id": "acct_1"})

    assert result is None
