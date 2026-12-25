import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock
import uuid

import pytest

from agentflow_core.context.tool_context import clear_context, set_auth_principal
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.knowledge.catalog import KnowledgeBaseCatalogEntry
from agentflow_core.mentions.providers import get_provider
from agentflow_core.plugins.contracts import ScopeRef
from tests.utils.principal_fakes import human_principal


def _scoped_principal(*, allowed_id: str | None = None) -> AuthenticatedPrincipal:
    return human_principal(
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


async def test_kb_mention_search_hides_signed_scope_denials(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        _provider_module(), "runtime_visible_knowledge_base_scope", AsyncMock(side_effect=lambda ids: ids)
    )
    kb_id = str(uuid.uuid4())
    monkeypatch.setattr(_provider_module(), "get_database", AsyncMock(return_value=object()))
    monkeypatch.setattr(
        _provider_module(),
        "list_knowledge_bases",
        AsyncMock(return_value=[KnowledgeBaseCatalogEntry(id=kb_id, name="Denied", description="Secret")]),
    )

    results = await get_provider("knowledge_base").search(
        _definition(),
        query="",
        context=SimpleNamespace(current_user=_scoped_principal(), agent_id=None),
    )

    assert results == []


async def test_kb_mention_search_keeps_a_kb_inside_signed_scope(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        _provider_module(), "runtime_visible_knowledge_base_scope", AsyncMock(side_effect=lambda ids: ids)
    )
    kb_id = str(uuid.uuid4())
    monkeypatch.setattr(_provider_module(), "get_database", AsyncMock(return_value=object()))
    monkeypatch.setattr(
        _provider_module(),
        "list_knowledge_bases",
        AsyncMock(
            return_value=[
                KnowledgeBaseCatalogEntry(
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


async def test_kb_mention_hydration_hides_signed_scope_denials(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        _provider_module(), "runtime_visible_knowledge_base_scope", AsyncMock(side_effect=lambda ids: ids)
    )
    kb_id = str(uuid.uuid4())
    principal = _scoped_principal()
    set_auth_principal(principal)
    monkeypatch.setattr(_provider_module(), "get_database", AsyncMock(return_value=object()))
    monkeypatch.setattr(
        _provider_module(),
        "list_knowledge_bases",
        AsyncMock(return_value=[KnowledgeBaseCatalogEntry(id=kb_id, name="Denied", description=None)]),
    )
    try:
        result = await get_provider("knowledge_base").hydrate(_definition(), ref_id=kb_id)
    finally:
        clear_context()

    assert result is None


async def test_kb_mention_search_and_hydration_apply_owner_projection(monkeypatch: pytest.MonkeyPatch) -> None:
    local_id = str(uuid.uuid4())
    foreign_id = str(uuid.uuid4())
    catalog = [
        KnowledgeBaseCatalogEntry(id=local_id, name="Local", description=None),
        KnowledgeBaseCatalogEntry(id=foreign_id, name="Foreign policy", description="Secret"),
    ]
    project = AsyncMock(side_effect=lambda ids: [kb_id for kb_id in ids if kb_id == local_id])
    monkeypatch.setattr(_provider_module(), "get_database", AsyncMock(return_value=object()))
    monkeypatch.setattr(_provider_module(), "list_knowledge_bases", AsyncMock(return_value=catalog))
    monkeypatch.setattr(_provider_module(), "runtime_visible_knowledge_base_scope", project)

    results = await get_provider("knowledge_base").search(
        _definition(),
        query="",
        context=SimpleNamespace(current_user=human_principal(), agent_id="agent-1"),
    )
    hydrated = await get_provider("knowledge_base").hydrate(_definition(), ref_id=foreign_id)

    assert [result.id for result in results] == [local_id]
    assert hydrated is None
    assert project.await_count == 2
    assert project.await_args_list[0].args[0] == [local_id, foreign_id]
    assert project.await_args_list[1].args[0] == [foreign_id]


async def test_kb_mention_bulk_hydration_batches_catalog_and_owner_projection(monkeypatch: pytest.MonkeyPatch) -> None:
    local_id = str(uuid.uuid4())
    foreign_id = str(uuid.uuid4())
    catalog = [
        KnowledgeBaseCatalogEntry(id=local_id, name="Local", description=None),
        KnowledgeBaseCatalogEntry(id=foreign_id, name="Foreign", description=None),
    ]
    list_kbs = AsyncMock(return_value=catalog)
    project = AsyncMock(return_value=[local_id])
    monkeypatch.setattr(_provider_module(), "get_database", AsyncMock(return_value=object()))
    monkeypatch.setattr(_provider_module(), "list_knowledge_bases", list_kbs)
    monkeypatch.setattr(_provider_module(), "runtime_visible_knowledge_base_scope", project)

    hydrated = await get_provider("knowledge_base").hydrate_many(
        _definition(),
        ref_ids=[local_id, foreign_id],
    )

    assert hydrated[local_id] is not None
    assert hydrated[local_id].name == "Local"
    assert hydrated[foreign_id] is None
    list_kbs.assert_awaited_once()
    project.assert_awaited_once_with([local_id, foreign_id])
