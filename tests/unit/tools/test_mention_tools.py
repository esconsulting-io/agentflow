"""Tests for agent-initiated mention resolution.

The tool must resolve through the same path an inbound ``@`` mention takes.
Every test therefore compares against ``resolve_entities`` directly rather than
asserting a hand-written expected string, so the two paths cannot drift apart.
"""

from __future__ import annotations

import pytest

from framework.context import entity_resolvers
from framework.exceptions import ToolError
from framework.mentions.models import MentionDefinition
from framework.prompts.context_aggregation import render_resolved_mention
from tools.mentions import mention_tools

KB_CONTEXT = '<knowledge_base_context id="kb-1" name="Sales Playbook">\n- Documents: 12\n</knowledge_base_context>'


class _Db:
    """Minimal mention catalog + availability surface."""

    def __init__(self, tenant_definition: MentionDefinition | None = None, availability: dict | None = None):
        self.tenant_definition = tenant_definition
        self.availability = availability or {}

    async def list_db_mention_type_availability(self) -> dict:
        return self.availability

    async def get_db_mention_type_availability(self, mention_type_key: str):
        return self.availability.get(mention_type_key)

    async def get_db_mention_type(self, *, id=None, key=None):
        _ = (id, key)
        return self.tenant_definition


@pytest.fixture(autouse=True)
def _isolate_resolvers():
    snapshot = dict(entity_resolvers._resolvers)
    entity_resolvers._resolvers.clear()
    yield
    entity_resolvers._resolvers.clear()
    entity_resolvers._resolvers.update(snapshot)


@pytest.fixture
def db(monkeypatch):
    instance = _Db()

    async def _get_database():
        return instance

    monkeypatch.setattr(mention_tools, "get_database", _get_database)
    return instance


def _register_kb_resolver(seen: list | None = None):
    @entity_resolvers.entity_resolver("knowledge_base")
    async def resolve(refs):
        if seen is not None:
            seen.extend(refs)
        return [
            {
                "system": "knowledge_base",
                "type": "knowledge_base",
                "id": ref["ref_id"],
                "name": "Sales Playbook",
                "content": KB_CONTEXT,
            }
            for ref in refs
            if ref["ref_id"] == "kb-1"
        ]


@pytest.mark.asyncio
async def test_pull_returns_the_same_context_as_an_inbound_mention(db):
    """The drift guard: agent-initiated and user-initiated resolution must agree."""
    _register_kb_resolver()

    pushed = await entity_resolvers.resolve_entities(
        [{"ref_system": "knowledge_base", "ref_type": "knowledge_base", "ref_id": "kb-1"}],
        db=db,
    )
    pulled = await mention_tools.get_mention_context.func(mention_type="knowledge_base", mention_id="kb-1")

    assert render_resolved_mention(pushed.entities[0]) in pulled


@pytest.mark.asyncio
async def test_system_mention_routes_by_its_ref_config(db):
    seen: list = []
    _register_kb_resolver(seen)

    await mention_tools.get_mention_context.func(mention_type="knowledge_base", mention_id="kb-1")

    assert seen == [{"ref_system": "knowledge_base", "ref_type": "knowledge_base", "ref_id": "kb-1"}]


@pytest.mark.asyncio
async def test_tenant_mention_type_resolves_with_no_per_type_code(db):
    """A mention type created after deploy resolves through the dynamic system."""
    db.tenant_definition = {
        "id": "3f4e1a2b-1111-4222-8333-444455556666",
        "key": "ticket",
        "label": "Support ticket",
        "description": "",
        "trigger": "@",
        "icon": "keyword-tag",
        "icon_color": "gray",
        "provider_key": "static",
        "source_config": {},
        "display_config": {},
        "drawer_config": {},
        "hover_config": {},
        "enrichment_config": {},
    }
    seen: list = []

    @entity_resolvers.entity_resolver("dynamic")
    async def resolve(refs):
        seen.extend(refs)
        return [{"system": "dynamic", "type": "ticket", "id": "SUP-42", "name": "Billing", "content": "<ticket/>"}]

    result = await mention_tools.get_mention_context.func(
        mention_type="3f4e1a2b-1111-4222-8333-444455556666",
        mention_id="SUP-42",
    )

    assert "<ticket/>" in result
    assert seen == [
        {
            "ref_system": "dynamic",
            "ref_type": "ticket",
            "ref_id": "SUP-42",
            "metadata": {"mention_type_id": "3f4e1a2b-1111-4222-8333-444455556666"},
        }
    ]


@pytest.mark.asyncio
async def test_deleted_entity_raises_instead_of_returning_a_stale_stub(db):
    _register_kb_resolver()

    with pytest.raises(ToolError, match="No knowledge base with id `kb-gone` is visible to you"):
        await mention_tools.get_mention_context.func(mention_type="knowledge_base", mention_id="kb-gone")


@pytest.mark.asyncio
async def test_unknown_mention_type_raises(db):
    with pytest.raises(ToolError, match="Unknown mention type `not_a_type`"):
        await mention_tools.get_mention_context.func(mention_type="not_a_type", mention_id="x")


@pytest.mark.asyncio
async def test_tenant_disabled_mention_type_raises_rather_than_reporting_not_found(db):
    """A disabled type is a configuration state, not a missing entity — say so."""
    db.availability = {"knowledge_base": False}
    _register_kb_resolver()

    with pytest.raises(ToolError, match="not enabled for this tenant"):
        await mention_tools.get_mention_context.func(mention_type="knowledge_base", mention_id="kb-1")
