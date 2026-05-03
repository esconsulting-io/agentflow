from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from framework.context.tool_context import clear_context, set_full_context
from tools.internal import retrieval as retrieval_module

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def reset_tool_context():
    clear_context()
    yield
    clear_context()


async def _fake_registered_kbs(**_kwargs):
    return [
        SimpleNamespace(id="private-kb", name="Private", is_public=False, created_by_user_id="auth0|owner"),
        SimpleNamespace(id="public-kb", name="Public", is_public=True, created_by_user_id="auth0|other"),
    ]


@pytest.mark.asyncio
async def test_retrieval_kb_discovery_keeps_private_kbs_for_tenant_admin(monkeypatch):
    monkeypatch.setattr(retrieval_module, "list_registered_knowledge_bases", _fake_registered_kbs)
    set_full_context(
        bearer_token=None,
        tenant_id="syncly",
        user_id="auth0|admin",
        is_tenant_admin=True,
    )

    kbs = await retrieval_module._get_available_kbs()

    assert [kb.id for kb in kbs] == ["private-kb", "public-kb"]


@pytest.mark.asyncio
async def test_retrieval_kb_discovery_filters_private_kbs_for_non_owner(monkeypatch):
    monkeypatch.setattr(retrieval_module, "list_registered_knowledge_bases", _fake_registered_kbs)
    set_full_context(
        bearer_token=None,
        tenant_id="syncly",
        user_id="auth0|reader",
    )

    kbs = await retrieval_module._get_available_kbs()

    assert [kb.id for kb in kbs] == ["public-kb"]


@pytest.mark.asyncio
async def test_retrieval_kb_discovery_does_not_fallback_to_public_kbs_for_unassigned_agent(monkeypatch):
    class _Db:
        async def get_knowledge_bases(self, _agent_id: str) -> list[str]:
            return []

    async def _unexpected_list_registered_kbs(**_kwargs):
        raise AssertionError("Unassigned agents must not list tenant KBs")

    monkeypatch.setattr(retrieval_module, "list_registered_knowledge_bases", _unexpected_list_registered_kbs)
    monkeypatch.setattr("framework.database.connection.get_database", AsyncMock(return_value=_Db()))
    set_full_context(
        bearer_token=None,
        tenant_id="syncly",
        user_id="auth0|reader",
        agent_id="agent-without-kbs",
    )

    assert await retrieval_module._get_available_kbs(agent_id="agent-without-kbs") == []
