import asyncio

import pytest

from content_packs.syncly.entity_resolvers import crm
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
    _, _, account = crm._format_account_context({"accountId": 'acct"<1>', "accountName": 'Acme " <Co>'})
    _, _, contact = crm._format_contact_context({"id": 'contact"<1>', "firstName": 'Ada " <', "lastName": "Lovelace>"})
    _, _, contact_with_named_id = crm._format_contact_context(
        {"contactId": 'contact"<2>', "firstName": 'Grace " <', "lastName": "Hopper>"}
    )
    _, _, opportunity = crm._format_opportunity_context({"id": 'opp"<1>', "name": 'Renewal " <2026>'})
    _, _, opportunity_with_named_id = crm._format_opportunity_context(
        {"opportunityId": 'opp"<2>', "name": 'Expansion " <2026>'}
    )

    assert '<account_context id="acct&quot;&lt;1&gt;" name="Acme &quot; &lt;Co&gt;">' in account
    assert '<contact_context id="contact&quot;&lt;1&gt;" name="Ada &quot; &lt; Lovelace&gt;">' in contact
    assert '<contact_context id="contact&quot;&lt;2&gt;" name="Grace &quot; &lt; Hopper&gt;">' in contact_with_named_id
    assert '<opportunity_context id="opp&quot;&lt;1&gt;" name="Renewal &quot; &lt;2026&gt;">' in opportunity
    assert (
        '<opportunity_context id="opp&quot;&lt;2&gt;" name="Expansion &quot; &lt;2026&gt;">'
        in opportunity_with_named_id
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("record_type", "result_key", "record", "expected_name"),
    [
        ("account", "synclyAccount", {"accountId": "a1", "accountName": "NewCo"}, "NewCo"),
        ("contact", "synclyContact", {"id": "c1", "firstName": "Ada", "lastName": "Lovelace"}, "Ada Lovelace"),
        ("opportunity", "synclyOpportunity", {"id": "o1", "name": "Q4 Renewal"}, "Q4 Renewal"),
    ],
)
async def test_crm_entity_name_comes_from_the_record_not_the_stale_ref_label(
    monkeypatch, record_type, result_key, record, expected_name
):
    """A record renamed after the ref was stored resolves to its current name."""

    async def _fake_execute_graphql(_operation, _query, *, variables, tool_name):
        assert tool_name == "crm_entity_resolver"
        assert variables
        return {result_key: record}

    monkeypatch.setattr(crm, "execute_graphql", _fake_execute_graphql)

    result = await crm._resolve_single(
        {
            "ref_system": "crm",
            "ref_type": record_type,
            "ref_id": record.get("id") or record["accountId"],
            "label": "OldCo — stale label that must never be rendered",
        }
    )

    assert result is not None
    assert result["name"] == expected_name
    assert f'name="{expected_name}"' in result["content"]
    assert "stale label" not in result["content"]


def test_crm_entity_resolver_does_not_repair_padded_resolved_ids():
    assert crm._canonical_record_id({"id": " contact-canonical-id "}, "id", fallback="contact-search-id") == (
        "contact-search-id"
    )
    assert crm._canonical_record_id({"id": 123}, "id", fallback="contact-search-id") == "contact-search-id"


@pytest.mark.asyncio
async def test_crm_entity_resolver_uses_resolved_contact_id_for_outer_and_inner_context(monkeypatch):
    async def _fake_execute_graphql(operation, query, variables, *, tool_name):
        assert operation == "GetSynclyContact"
        assert "synclyContact" in query
        assert variables == {"contactId": "contact-search-id"}
        assert tool_name == "crm_entity_resolver"
        return {
            "synclyContact": {
                "id": "contact-canonical-id",
                "firstName": "Ada",
                "lastName": "Lovelace",
                "email": "ada@example.com",
            }
        }

    monkeypatch.setattr(crm, "execute_graphql", _fake_execute_graphql)

    result = await crm._resolve_single(
        {
            "ref_system": "crm",
            "ref_type": "contact",
            "ref_id": "contact-search-id",
        }
    )

    assert result is not None
    assert result["id"] == "contact-canonical-id"
    assert '<contact_context id="contact-canonical-id"' in result["content"]


@pytest.mark.asyncio
async def test_crm_entity_resolver_catches_graphql_tool_error(monkeypatch):
    async def _raise_tool_error(*_args, **_kwargs):
        raise ToolError("GraphQL client not available", tool_name="crm_entity_resolver")

    monkeypatch.setattr(crm, "execute_graphql", _raise_tool_error)

    result = await crm._resolve_single({"ref_system": "crm", "ref_type": "account", "ref_id": "acct_1"})

    assert result is None
