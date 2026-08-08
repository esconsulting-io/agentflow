"""
Integration tests for the CRM context engine.

Tests the @prompt_block and @entity_resolver systems for CRM context.
"""

import asyncio
from unittest.mock import AsyncMock, patch

import pytest

from framework.context.entity_resolvers import (
    resolve_entities,
)
from framework.prompts.block_registry import (
    PromptBlockRegistration,
    PromptBlockRegistry,
    prompt_block,
    prompt_block_registry,
)


class _AvailabilityDb:
    async def list_db_mention_type_availability(self) -> dict[str, bool]:
        return {}


@pytest.fixture
def fresh_registry():
    """Provide a clean registry for each test."""
    registry = PromptBlockRegistry()
    return registry


@pytest.fixture(autouse=True)
def restore_global_prompt_block_registry():
    """Keep decorator side effects from leaking into later startup validation tests."""
    snapshot = dict(prompt_block_registry._blocks)
    yield
    prompt_block_registry._blocks = snapshot


class TestPromptBlockRegistry:
    """Tests for the prompt block registry and @prompt_block decorator."""

    async def test_register_and_retrieve_block(self, fresh_registry):
        reg = PromptBlockRegistration(
            name="test_block",
            builder=AsyncMock(return_value="<test>content</test>"),
            agents=["MainAgent"],
        )
        fresh_registry._register(reg)

        blocks = fresh_registry.list("MainAgent")
        assert len(blocks) == 1
        assert blocks[0].name == "test_block"

    async def test_agent_filtering(self, fresh_registry):
        fresh_registry._register(
            PromptBlockRegistration(
                name="main_only",
                builder=AsyncMock(return_value="a"),
                agents=["MainAgent"],
            )
        )
        fresh_registry._register(
            PromptBlockRegistration(
                name="sfdc_only",
                builder=AsyncMock(return_value="b"),
                agents=["RecordsAgent"],
            )
        )
        fresh_registry._register(
            PromptBlockRegistration(
                name="shared",
                builder=AsyncMock(return_value="c"),
                agents=["MainAgent", "RecordsAgent"],
            )
        )

        main_blocks = fresh_registry.list("MainAgent")
        sfdc_blocks = fresh_registry.list("RecordsAgent")

        assert {b.name for b in main_blocks} == {"main_only", "shared"}
        assert {b.name for b in sfdc_blocks} == {"sfdc_only", "shared"}

    async def test_build_blocks_runs_in_parallel(self, fresh_registry):
        call_order = []

        async def builder_a():
            call_order.append("a")
            return "<a>content</a>"

        async def builder_b():
            call_order.append("b")
            return "<b>content</b>"

        fresh_registry._register(
            PromptBlockRegistration(
                name="block_a",
                builder=builder_a,
                agents=["TestAgent"],
            )
        )
        fresh_registry._register(
            PromptBlockRegistration(
                name="block_b",
                builder=builder_b,
                agents=["TestAgent"],
            )
        )

        result = await fresh_registry.build_blocks("TestAgent")

        # ``build_blocks`` wraps each builder's body in ``<{block_name}>`` tags
        # (see ``wrap_prompt_block``) so the block registry produces a
        # consistently-named XML envelope regardless of what the builder emits.
        assert "block_a" in result
        assert "block_b" in result
        assert result["block_a"] == "<block_a>\n<a>content</a>\n</block_a>"
        assert result["block_b"] == "<block_b>\n<b>content</b>\n</block_b>"

    async def test_build_blocks_handles_failures_gracefully(self, fresh_registry):
        async def good_builder():
            return "<good>ok</good>"

        async def bad_builder():
            raise RuntimeError("GraphQL unavailable")

        fresh_registry._register(
            PromptBlockRegistration(
                name="good",
                builder=good_builder,
                agents=["TestAgent"],
            )
        )
        fresh_registry._register(
            PromptBlockRegistration(
                name="bad",
                builder=bad_builder,
                agents=["TestAgent"],
            )
        )

        result = await fresh_registry.build_blocks("TestAgent")

        assert "good" in result
        assert "bad" not in result

    async def test_build_blocks_skips_empty_results(self, fresh_registry):
        async def empty_builder():
            return ""

        async def none_builder():
            return None

        fresh_registry._register(
            PromptBlockRegistration(
                name="empty",
                builder=empty_builder,
                agents=["TestAgent"],
            )
        )
        fresh_registry._register(
            PromptBlockRegistration(
                name="none",
                builder=none_builder,
                agents=["TestAgent"],
            )
        )

        result = await fresh_registry.build_blocks("TestAgent")
        assert result == {}

    async def test_build_blocks_filters_by_names(self, fresh_registry):
        fresh_registry._register(
            PromptBlockRegistration(
                name="block_a",
                builder=AsyncMock(return_value="<a>content</a>"),
                agents=["TestAgent"],
            )
        )
        fresh_registry._register(
            PromptBlockRegistration(
                name="block_b",
                builder=AsyncMock(return_value="<b>content</b>"),
                agents=["TestAgent"],
            )
        )

        result = await fresh_registry.build_blocks("TestAgent", names=["block_b"])

        assert result == {"block_b": "<block_b>\n<b>content</b>\n</block_b>"}

    async def test_decorator_registers_globally(self):
        @prompt_block(name="decorator_test", agents=["TestDecoratorAgent"])
        async def my_block() -> str:
            return "<test>decorator</test>"

        blocks = prompt_block_registry.list("TestDecoratorAgent", role="agent")
        found = [b for b in blocks if b.name == "decorator_test"]
        assert len(found) == 1


class TestEntityResolvers:
    """Tests for the entity resolver registry."""

    async def test_resolve_entities_groups_by_system(self):
        # A resolver claims a ref by echoing its ref_id; an entity that claims
        # nothing leaves the ref reported unavailable, however good its content.
        crm_resolver = AsyncMock(
            return_value=[
                {
                    "system": "crm",
                    "type": "account",
                    "id": "001",
                    "ref_id": "001",
                    "name": "Acme",
                    "content": "<account>Acme</account>",
                },
            ]
        )
        slack_resolver = AsyncMock(
            return_value=[
                {
                    "system": "slack",
                    "type": "channel",
                    "id": "C123",
                    "ref_id": "C123",
                    "name": "#general",
                    "content": "Slack channel",
                },
            ]
        )

        with patch.dict(
            "framework.context.entity_resolvers._resolvers",
            {
                "crm": crm_resolver,
                "slack": slack_resolver,
            },
        ):
            refs = [
                {"ref_system": "crm", "ref_type": "account", "ref_id": "001"},
                {"ref_system": "slack", "ref_type": "channel", "ref_id": "C123"},
            ]
            result = await resolve_entities(refs, db=_AvailabilityDb())

        assert len(result.entities) == 2
        assert result.unavailable == []
        crm_resolver.assert_called_once()
        slack_resolver.assert_called_once()

    async def test_resolve_entities_dedupes_and_skips_malformed_refs(self):
        crm_resolver = AsyncMock(return_value=[])

        with patch.dict("framework.context.entity_resolvers._resolvers", {"crm": crm_resolver}, clear=True):
            refs = [
                {"ref_system": "crm", "ref_type": "account", "ref_id": "001"},
                {"ref_system": "crm", "ref_type": "account", "ref_id": "001"},
                {"ref_system": "crm", "ref_type": "", "ref_id": "bad"},
                {"ref_system": "crm", "ref_id": "missing-type"},
                {"ref_system": "crm", "ref_type": "contact", "ref_id": "003"},
                {"ref_system": "", "ref_type": "account", "ref_id": "004"},
                "not-a-ref",
            ]
            await resolve_entities(refs, db=_AvailabilityDb())

        crm_resolver.assert_called_once_with(
            [
                {"ref_system": "crm", "ref_type": "account", "ref_id": "001"},
                {"ref_system": "crm", "ref_type": "contact", "ref_id": "003"},
            ]
        )

    async def test_resolve_entities_caps_total_refs(self):
        crm_resolver = AsyncMock(return_value=[])

        with patch.dict("framework.context.entity_resolvers._resolvers", {"crm": crm_resolver}, clear=True):
            refs = [{"ref_system": "crm", "ref_type": "account", "ref_id": str(i)} for i in range(30)]
            await resolve_entities(refs, db=_AvailabilityDb())

        crm_resolver.assert_called_once()
        assert len(crm_resolver.call_args.args[0]) == 25

    async def test_resolve_entities_handles_timeout(self):
        async def slow_resolver(_refs):
            await asyncio.sleep(1)
            return [{"id": "too-late"}]

        with (
            patch.dict("framework.context.entity_resolvers._resolvers", {"crm": slow_resolver}, clear=True),
            patch("framework.context.entity_resolvers.RESOLVER_TIMEOUT_SEC", 0.01),
        ):
            result = await resolve_entities(
                [{"ref_system": "crm", "ref_type": "account", "ref_id": "001"}], db=_AvailabilityDb()
            )

        # A ref dropped by the timeout is reported, not silently missing: the
        # model must be able to tell "not attached" from "attached but lost".
        assert result.entities == []
        assert result.unavailable == [{"system": "crm", "type": "account", "id": "001", "reason": "timeout"}]

    async def test_resolve_entities_handles_unknown_system(self):
        with patch.dict("framework.context.entity_resolvers._resolvers", {}, clear=True):
            refs = [{"ref_system": "unknown", "ref_type": "thing", "ref_id": "1"}]
            result = await resolve_entities(refs, db=_AvailabilityDb())

        assert result.entities == []
        assert result.unavailable == [{"system": "unknown", "type": "thing", "id": "1", "reason": "unsupported"}]

    async def test_resolve_entities_handles_resolver_failure(self):
        failing_resolver = AsyncMock(side_effect=RuntimeError("Connection failed"))

        with patch.dict("framework.context.entity_resolvers._resolvers", {"crm": failing_resolver}):
            refs = [{"ref_system": "crm", "ref_type": "account", "ref_id": "001"}]
            result = await resolve_entities(refs, db=_AvailabilityDb())

        assert result.entities == []
        assert result.unavailable == [{"system": "crm", "type": "account", "id": "001", "reason": "error"}]

    async def test_resolve_entities_empty_refs(self):
        result = await resolve_entities([], db=_AvailabilityDb())
        assert result.entities == []
        assert result.unavailable == []


class TestCrmContextBlockIntegration:
    """Integration tests for CRM context blocks (requires mocked GraphQL)."""

    async def test_crm_context_block_produces_xml(self):
        mock_gql = AsyncMock()

        async def mock_execute(operation_name, _query, variables=None, **_kwargs):
            if operation_name == "MeProfile":
                return {
                    "me": {
                        "userId": "u1",
                        "email": "test@syncly.com",
                        "title": "CSM",
                        "department": "CS",
                        "managedReps": [],
                    }
                }
            if operation_name == "Integrations":
                return {
                    "integrations": [
                        {"uuid": "i1", "type": "salesforce", "isConnected": True, "identity": {"userId": "005xx"}}
                    ]
                }
            if operation_name == "GetAllFiscalQuarters":
                return {"getAllFiscalQuarters": []}
            if operation_name == "GetOwnedAccounts":
                assert variables == {"query": {"userId": "u1"}}
                return {"getOwnedAccounts": [{"id": "a1", "name": "Acme"}]}
            raise AssertionError(f"Unexpected operation: {operation_name}")

        mock_gql.execute = AsyncMock(side_effect=mock_execute)

        import sys

        import framework.prompts  # noqa: F401

        crm_mod = sys.modules["_prompts.crm_context"]

        with (
            patch("framework.services.graphql_client.get_graphql_client", return_value=mock_gql),
            patch("framework.context.tool_context.get_bearer_token", return_value="test-bearer"),
        ):
            result = await crm_mod.render()

        assert "<crm_context>" in result
        assert "crm_user_id: 005xx" in result
        assert "accounts_owned: 1" in result
        assert "title:" not in result
        assert "department:" not in result
        assert "rep_hierarchy:" not in result
        assert "</crm_context>" in result

    async def test_crm_field_mappings_block(self):
        mock_data = {
            "mappings": [
                {"uuid": "1", "fieldObject": "accounts", "fieldName": "revenueKey", "fieldLocator": "AnnualRevenue"},
                {"uuid": "2", "fieldObject": "opportunities", "fieldName": "closeDateKey", "fieldLocator": "CloseDate"},
                {"uuid": "3", "fieldObject": "accounts", "fieldName": "revenueKey", "fieldLocator": "Revenue__c"},
            ]
        }

        import sys

        import framework.prompts  # noqa: F401

        mappings_mod = sys.modules["_prompts.crm_field_mappings"]

        with patch.object(mappings_mod, "execute_graphql", return_value=mock_data):
            result = await mappings_mod.render()

        assert "<crm_field_mappings>" in result
        assert "We centralize provider data in a standardized warehouse." in result
        assert "A non-exhaustive list of known canonical field names:" in result
        assert (
            "Call get_record_fields only for custom columns, metric fields, picklist options, field IDs, or writable "
            "fields not established here"
        ) in result
        assert "with writable=true" in result
        assert "Do not assume native Salesforce or HubSpot field names exist in the warehouse." in result
        assert "  accounts:\n    - revenueKey" in result
        assert "  opportunities:\n    - closeDateKey" in result
        assert result.count("revenueKey") == 1
        assert "AnnualRevenue" not in result
        assert "Revenue__c" not in result
        assert "CloseDate" not in result
        assert "fieldLocator" not in mappings_mod._MAPPINGS_QUERY


class TestCrmEntityResolverIntegration:
    """Integration tests for the CRM entity resolver."""

    async def test_resolve_account_entity(self):
        mock_data = {
            "synclyAccount": {
                "id": "a1",
                "uuid": "uuid-1",
                "name": "Acme Corp",
                "domain": "acme.com",
                "sourceRecord": {"Industry": "Technology", "AnnualRevenue": 5000000},
                "customFields": {},
                "metrics": {},
                "externalIds": [],
            }
        }

        with patch("content_packs.syncly.entity_resolvers.crm.execute_graphql", return_value=mock_data):
            from content_packs.syncly.entity_resolvers.crm import resolve_crm_entities

            result = await resolve_crm_entities(
                [
                    {"ref_system": "crm", "ref_type": "account", "ref_id": "a1", "label": "Acme Corp"},
                ]
            )

        assert len(result) == 1
        entity = result[0]
        assert entity["system"] == "crm"
        assert entity["type"] == "account"
        assert entity["id"] == "a1"
        assert "<account_context" in entity["content"]
        assert "Acme Corp" in entity["content"]
        assert "Technology" in entity["content"]

    async def test_resolve_mixed_entity_types(self):
        async def mock_gql(_op_name, query, _variables=None, **_kwargs):
            if "synclyAccount" in query:
                return {
                    "synclyAccount": {
                        "id": "a1",
                        "name": "Acme",
                        "sourceRecord": {},
                        "customFields": {},
                        "metrics": {},
                        "externalIds": [],
                    }
                }
            if "synclyContact" in query:
                return {
                    "synclyContact": {
                        "id": "c1",
                        "name": "John",
                        "email": "john@acme.com",
                        "sourceRecord": {},
                        "customFields": {},
                        "metrics": {},
                        "externalIds": [],
                    }
                }
            return {}

        with patch("content_packs.syncly.entity_resolvers.crm.execute_graphql", side_effect=mock_gql):
            from content_packs.syncly.entity_resolvers.crm import resolve_crm_entities

            result = await resolve_crm_entities(
                [
                    {"ref_system": "crm", "ref_type": "account", "ref_id": "a1"},
                    {"ref_system": "crm", "ref_type": "contact", "ref_id": "c1"},
                ]
            )

        assert len(result) == 2
        types = {r["type"] for r in result}
        assert types == {"account", "contact"}
