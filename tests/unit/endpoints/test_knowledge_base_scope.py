from unittest.mock import AsyncMock

from fastapi import HTTPException, Request
import pytest

from agentflow_core.app.endpoints import knowledge_base_scope
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.plugins.contracts import ScopeRef
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id


def _user(user_id: str = canonical_test_user_id("auth0|reader")) -> AuthenticatedPrincipal:
    return authenticated_principal_fixture(user_id=user_id, email="reader@example.com", tenant_name="contoso")


class _FakeDb:
    async def get_knowledge_bases(self, agent_id: str) -> list[str]:
        assert agent_id == "agent-db-id"
        return ["private-kb"]


async def test_agent_kb_scope_empty_list_is_authoritative():
    assert (
        await knowledge_base_scope.resolve_agent_knowledge_base_scope(
            db=_FakeDb(),
            agent_db_id="agent-db-id",
            agent_name="MainAgent",
            requested_kb_ids=[],
            current_user=_user(),
        )
        == []
    )


async def test_requested_agent_kb_scope_none_does_not_touch_database(monkeypatch):
    monkeypatch.setattr(
        knowledge_base_scope,
        "get_database",
        pytest.fail,
    )
    assert (
        await knowledge_base_scope.resolve_requested_agent_knowledge_base_scope(
            db=None,
            agent_db_id="agent-db-id",
            agent_name="MainAgent",
            requested_kb_ids=None,
            current_user=_user(),
        )
        is None
    )


async def test_implicit_scope_does_not_copy_root_assignments_to_delegated_agents(monkeypatch) -> None:
    from agentflow_core.context.tool_context import clear_context, get_knowledge_base_scope
    from agentflow_core.plugins.knowledge_scope import KnowledgeBaseScopeAuthority, KnowledgeBaseScopeProjection

    owner = ScopeRef(provider="fabrikam", scope_type="hq", scope_id="hq-1")
    context = KnowledgeBaseScopeProjection(authority=KnowledgeBaseScopeAuthority(selected_path=(owner,)))
    monkeypatch.setattr(knowledge_base_scope, "resolve_knowledge_base_scope", AsyncMock(return_value=context))
    request = Request({"type": "http", "headers": []})
    try:
        result = await knowledge_base_scope.resolve_requested_agent_knowledge_base_scope(
            db=object(),
            agent_db_id="root",
            agent_name="MainAgent",
            requested_kb_ids=None,
            current_user=_user(),
            http_request=request,
        )
        assert result is None
        assert get_knowledge_base_scope().authority.selected_path == (owner,)
    finally:
        clear_context()


async def test_agent_kb_scope_rejects_duplicate_ids_before_database_access():
    class MultiKbDb:
        async def get_knowledge_bases(self, agent_id: str) -> list[str]:
            pytest.fail(f"database accessed for duplicate KB scope on {agent_id}")

    with pytest.raises(HTTPException) as exc_info:
        await knowledge_base_scope.resolve_agent_knowledge_base_scope(
            db=MultiKbDb(),
            agent_db_id="agent-db-id",
            agent_name="MainAgent",
            requested_kb_ids=["kb-1", "kb-1", "kb-2"],
            current_user=_user(),
        )

    assert exc_info.value.status_code == 400
    assert exc_info.value.detail == "knowledge_bases cannot contain duplicate values"
