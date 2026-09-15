from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from framework.context.tool_context import clear_context, set_knowledge_bases
from framework.exceptions import ToolError
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id, set_full_context_fixture
from tools.internal import retrieval as retrieval_module

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def reset_tool_context():
    clear_context()
    yield
    clear_context()


async def _fake_registered_kbs(**_kwargs):
    return [
        SimpleNamespace(
            id="private-kb", name="Private", is_public=False, created_by_user_id=canonical_test_user_id("auth0|owner")
        ),
        SimpleNamespace(
            id="public-kb", name="Public", is_public=True, created_by_user_id=canonical_test_user_id("auth0|other")
        ),
    ]


@pytest.mark.asyncio
async def test_retrieval_kb_discovery_keeps_private_kbs_for_tenant_admin(monkeypatch):
    monkeypatch.setattr(retrieval_module, "list_registered_knowledge_bases", _fake_registered_kbs)
    set_full_context_fixture(
        bearer_token=None,
        tenant_id="syncly",
        user_id=canonical_test_user_id("auth0|admin"),
        is_tenant_admin=True,
    )

    kbs = await retrieval_module._get_available_kbs(["private-kb", "public-kb"])

    assert [kb.id for kb in kbs] == ["private-kb", "public-kb"]


@pytest.mark.asyncio
async def test_retrieval_kb_discovery_filters_private_kbs_for_non_owner(monkeypatch):
    monkeypatch.setattr(retrieval_module, "list_registered_knowledge_bases", _fake_registered_kbs)
    set_full_context_fixture(
        bearer_token=None,
        tenant_id="syncly",
        user_id=canonical_test_user_id("auth0|reader"),
    )

    kbs = await retrieval_module._get_available_kbs(["private-kb", "public-kb"])

    assert [kb.id for kb in kbs] == ["public-kb"]


@pytest.mark.asyncio
async def test_kb_discovery_without_agent_scope_or_filter_refuses_tenant_wide_search(monkeypatch):
    async def _unexpected_list_registered_kbs(**_kwargs):
        raise AssertionError("Context-less callers must not list tenant KBs")

    monkeypatch.setattr(retrieval_module, "list_registered_knowledge_bases", _unexpected_list_registered_kbs)
    set_full_context_fixture(
        bearer_token=None,
        tenant_id="syncly",
        user_id=canonical_test_user_id("auth0|reader"),
    )

    with pytest.raises(ToolError, match="agent execution context"):
        await retrieval_module._get_available_kbs()


@pytest.mark.asyncio
async def test_retrieval_kb_discovery_does_not_fallback_to_public_kbs_for_unassigned_agent(monkeypatch):
    class _Db:
        async def get_knowledge_bases(self, _agent_id: str) -> list[str]:
            return []

    async def _unexpected_list_registered_kbs(**_kwargs):
        raise AssertionError("Unassigned agents must not list tenant KBs")

    monkeypatch.setattr(retrieval_module, "list_registered_knowledge_bases", _unexpected_list_registered_kbs)
    monkeypatch.setattr("framework.database.connection.get_database", AsyncMock(return_value=_Db()))
    set_full_context_fixture(
        bearer_token=None,
        tenant_id="syncly",
        user_id=canonical_test_user_id("auth0|reader"),
        agent_id="agent-without-kbs",
    )

    assert await retrieval_module._get_available_kbs(agent_id="agent-without-kbs") == []


@pytest.mark.asyncio
async def test_retrieval_empty_run_scope_disables_kbs(monkeypatch):
    class _Db:
        async def get_knowledge_bases(self, _agent_id: str) -> list[str]:
            return ["public-kb"]

    async def _unexpected_list_registered_kbs(**_kwargs):
        raise AssertionError("Empty run-scoped KB allowlist must not fetch assigned KBs")

    monkeypatch.setattr(retrieval_module, "list_registered_knowledge_bases", _unexpected_list_registered_kbs)
    monkeypatch.setattr("framework.database.connection.get_database", AsyncMock(return_value=_Db()))
    set_full_context_fixture(
        bearer_token=None,
        tenant_id="syncly",
        user_id=canonical_test_user_id("auth0|reader"),
        agent_id="agent-with-kbs",
    )
    set_knowledge_bases([])

    assert await retrieval_module._get_available_kbs(agent_id="agent-with-kbs") == []


@pytest.mark.asyncio
async def test_retrieval_omitted_run_scope_filters_denied_assigned_kb_and_keeps_sibling(monkeypatch):
    class _Db:
        async def get_knowledge_bases(self, _agent_id: str) -> list[str]:
            return ["private-kb", "public-kb"]

    monkeypatch.setattr(retrieval_module, "list_registered_knowledge_bases", _fake_registered_kbs)
    monkeypatch.setattr("framework.database.connection.get_database", AsyncMock(return_value=_Db()))
    monkeypatch.setattr(
        retrieval_module,
        "runtime_resource_is_enabled",
        lambda _principal, *, resource_id, **_kwargs: resource_id != "private-kb",
    )
    set_full_context_fixture(
        bearer_token=None,
        tenant_id="syncly",
        user_id=canonical_test_user_id("auth0|admin"),
        is_tenant_admin=True,
        agent_id="agent-with-kbs",
    )

    kbs = await retrieval_module._get_available_kbs(agent_id="agent-with-kbs")

    assert [kb.id for kb in kbs] == ["public-kb"]


@pytest.mark.asyncio
async def test_retrieval_omitted_run_scope_honors_signed_empty_kb_projection(monkeypatch):
    class _Db:
        async def get_knowledge_bases(self, _agent_id: str) -> list[str]:
            return ["private-kb", "public-kb"]

    monkeypatch.setattr(retrieval_module, "list_registered_knowledge_bases", _fake_registered_kbs)
    monkeypatch.setattr("framework.database.connection.get_database", AsyncMock(return_value=_Db()))
    principal = authenticated_principal_fixture(
        user_id=canonical_test_user_id("auth0|admin"),
        tenant_name="syncly",
        runtime_provider="external",
        runtime_scope_path=[{"provider": "external", "scopeType": "account", "scopeId": "account-1"}],
        runtime_effective_config={},
        runtime_context={
            "effectiveConfigDetail": {
                "effectiveResourceBindings": [],
                "governedResourceTypes": ["knowledge_base"],
                "resourceDecisions": [],
            }
        },
    )
    set_full_context_fixture(
        bearer_token=None,
        tenant_id="syncly",
        user_id=principal.user_id,
        is_tenant_admin=True,
        agent_id="agent-with-kbs",
        auth_principal=principal,
    )

    assert await retrieval_module._get_available_kbs(agent_id="agent-with-kbs") == []
