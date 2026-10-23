import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock
import uuid

import pytest

from framework.context.tool_context import clear_context, set_auth_principal
from framework.knowledge_bases import KnowledgeBase
from framework.mentions.providers import get_provider
from framework.plugins.contracts import ScopeRef

pytestmark = pytest.mark.unit


def _scoped_principal(*, allowed_id: str | None = None) -> SimpleNamespace:
    return SimpleNamespace(
        user_id="user-1",
        runtime_provider="external",
        runtime_scope_path=[{"provider": "external", "scopeType": "account", "scopeId": "account-1"}],
        runtime_effective_config={},
        runtime_context={
            "effectiveConfigDetail": {
                "effectiveResourceBindings": (
                    [{"resource_type": "knowledge_base", "resource_id": allowed_id, "binding_action": "add"}]
                    if allowed_id is not None
                    else []
                ),
                "governedResourceTypes": ["knowledge_base"],
                "resourceDecisions": [],
            }
        },
    )


def _definition() -> SimpleNamespace:
    return SimpleNamespace(
        key="knowledge_base",
        icon="database",
        icon_color=None,
        ref_config={"system": "agentflow", "type": "knowledge_base"},
    )


def _provider_module():
    return sys.modules[get_provider("knowledge_base").__class__.__module__]


@pytest.mark.asyncio
async def test_kb_mention_search_hides_signed_scope_denials(monkeypatch: pytest.MonkeyPatch) -> None:
    kb_id = str(uuid.uuid4())
    monkeypatch.setattr(_provider_module(), "get_database", AsyncMock(return_value=object()))
    monkeypatch.setattr(
        _provider_module(),
        "list_knowledge_bases",
        AsyncMock(return_value=[KnowledgeBase(id=kb_id, name="Denied", description="Secret")]),
    )

    results = await get_provider("knowledge_base").search(
        _definition(),
        query="",
        context=SimpleNamespace(current_user=_scoped_principal(), agent_id=None),
    )

    assert results == []


@pytest.mark.asyncio
async def test_kb_mention_search_keeps_a_kb_inside_signed_scope(monkeypatch: pytest.MonkeyPatch) -> None:
    kb_id = str(uuid.uuid4())
    monkeypatch.setattr(_provider_module(), "get_database", AsyncMock(return_value=object()))
    monkeypatch.setattr(
        _provider_module(),
        "list_knowledge_bases",
        AsyncMock(
            return_value=[
                KnowledgeBase(
                    id=kb_id,
                    name="Allowed",
                    description=None,
                    owner_scope=ScopeRef(provider="external", scope_type="account", scope_id="account-1"),
                )
            ]
        ),
    )

    results = await get_provider("knowledge_base").search(
        _definition(),
        query="",
        context=SimpleNamespace(current_user=_scoped_principal(allowed_id=kb_id), agent_id=None),
    )

    assert [result.id for result in results] == [kb_id]


@pytest.mark.asyncio
async def test_kb_mention_hydration_hides_signed_scope_denials(monkeypatch: pytest.MonkeyPatch) -> None:
    kb_id = str(uuid.uuid4())
    principal = _scoped_principal()
    set_auth_principal(principal)
    monkeypatch.setattr(_provider_module(), "get_database", AsyncMock(return_value=object()))
    monkeypatch.setattr(
        _provider_module(),
        "list_knowledge_bases",
        AsyncMock(return_value=[KnowledgeBase(id=kb_id, name="Denied", description=None)]),
    )
    try:
        result = await get_provider("knowledge_base").hydrate(_definition(), ref_id=kb_id)
    finally:
        clear_context()

    assert result is None
