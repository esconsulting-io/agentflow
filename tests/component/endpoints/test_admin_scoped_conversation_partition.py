"""Scoped admin conversation APIs and chat agree on one partition once activated.

Reproduces the Admin sequence from live QA: ``POST /conversations`` with the
admin bearer and selected-scope headers, then ``POST /agents/{id}/chat`` on the
returned handle. Chat looks the conversation up in the partition of the
verified selection, so creation, listing, and reads must use the same one, and
a sibling account must never see or continue it.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from typing import Any
from unittest.mock import AsyncMock

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
import pytest
from starlette.requests import Request

from agentflow_core import conversation_access
from agentflow_core.app import agent_start_service as execution
from agentflow_core.app.endpoints import conversation_read_scope, conversations, execution_principal, scope_selection
from agentflow_core.context.tool_context import clear_context, set_auth_principal
from agentflow_core.conversation_management import conversation_service
from agentflow_core.database.base import ConversationData
from agentflow_core.database.connection import set_current_tenant
from agentflow_core.database.conversation_pages import ConversationPage
from agentflow_core.execution import runtime_partition
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.identity.scope_partition import canonical_scope_partition
from agentflow_core.plugins.contracts import ScopeOption, ScopePath, ScopeRef
from agentflow_core.scoping.scoped_config_effective_service import EffectiveScopedConfig
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id

_TENANT = "fabrikam_fitness"
_AGENT_ID = "314c9222-0000-4000-8000-000000000001"
_HQ = ScopeRef(provider="fabrikam", scope_type="hq", scope_id="mt-fabrikam-studios-hq")
_EAST_RIVER = ScopeRef(provider="fabrikam", scope_type="account", scope_id="mt-east-river-studio")
_NORTH_LOOP = ScopeRef(provider="fabrikam", scope_type="account", scope_id="mt-north-loop-studio")


def _path(leaf: ScopeRef) -> ScopePath:
    hq = ScopeOption(ref=_HQ, display_name="Fabrikam Studios HQ")
    if leaf == _HQ:
        return ScopePath(segments=(hq,))
    return ScopePath(segments=(hq, ScopeOption(ref=leaf, display_name=leaf.scope_id, parent_ref=_HQ)))


def _partition(leaf: ScopeRef) -> str:
    return canonical_scope_partition(
        _TENANT,
        [
            {"provider": s.ref.provider, "scopeType": s.ref.scope_type, "scopeId": s.ref.scope_id}
            for s in _path(leaf).segments
        ],
    )


def _headers(leaf: ScopeRef) -> dict[str, str]:
    return {
        "X-AgentFlow-Scope-Provider": leaf.provider,
        "X-AgentFlow-Scope-Type": leaf.scope_type,
        "X-AgentFlow-Scope-Id": leaf.scope_id,
    }


def _admin() -> AuthenticatedPrincipal:
    return authenticated_principal_fixture(
        user_id=canonical_test_user_id("fabrikam-admin-dev|admin-1"),
        tenant_name=_TENANT,
        token_scopes=["agentflow:admin"],
    )


class _PartitionedConversationStore:
    """In-memory stand-in that applies the database's partition predicates."""

    def __init__(self) -> None:
        self.rows: dict[str, ConversationData] = {}

    @staticmethod
    def _visible(
        row: ConversationData, scope_partition_key: str | None, scope_partition_keys: tuple[str, ...] | None = None
    ) -> bool:
        return (scope_partition_key is None or row.scope_partition_key == scope_partition_key) and (
            scope_partition_keys is None or row.scope_partition_key in scope_partition_keys
        )

    async def create_conversation(
        self, conversation: ConversationData, *, current_principal, session
    ) -> ConversationData:
        self.rows[conversation.id] = conversation
        return conversation

    async def get_conversation(
        self,
        conversation_id: str,
        *,
        user_id: str | None = None,
        scope_partition_key: str | None = None,
        scope_partition_keys: tuple[str, ...] | None = None,
    ) -> ConversationData | None:
        row = self.rows.get(conversation_id)
        if row is None or not self._visible(row, scope_partition_key, scope_partition_keys):
            return None
        if user_id is not None and row.owner_user_id != user_id:
            return None
        return row.model_copy(update={"access_level": "owner"})

    async def verify_conversation_access(
        self,
        conversation_id: str,
        user_id: str,
        *,
        required_access_level: str,
        scope_partition_key: str | None = None,
        session: Any | None = None,
    ) -> bool:
        return (
            await self.get_conversation(conversation_id, user_id=user_id, scope_partition_key=scope_partition_key)
            is not None
        )

    @asynccontextmanager
    async def async_session_factory(self) -> AsyncIterator[Any]:
        yield AsyncMock()

    def _listed(self, kwargs: dict[str, Any]) -> list[ConversationData]:
        return [
            row
            for row in self.rows.values()
            if self._visible(row, kwargs.get("scope_partition_key"), kwargs.get("scope_partition_keys"))
            and row.owner_user_id == kwargs.get("user_id")
        ]

    async def list_conversations(self, **kwargs: Any) -> list[ConversationData]:
        return self._listed(kwargs)

    async def count_conversations(self, **kwargs: Any) -> int:
        return len(self._listed(kwargs))

    async def list_conversation_page(self, *, filters, partition_keys, limit, after, legacy_offset, session):
        rows = [
            row
            for row in self.rows.values()
            if self._visible(row, None, partition_keys) and row.owner_user_id == filters.user_id
        ]
        return ConversationPage(rows[:limit], len(rows) > limit)


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> Iterator[_PartitionedConversationStore]:
    store = _PartitionedConversationStore()
    monkeypatch.setattr(conversation_service, "ConversationReadStore", lambda owner: owner)
    monkeypatch.setattr(conversation_service, "ConversationStore", lambda owner: owner)
    monkeypatch.setattr(conversation_service, "get_database", AsyncMock(return_value=store))
    monkeypatch.setattr(conversations, "get_database", AsyncMock(return_value=store))
    monkeypatch.setattr(conversation_access, "ConversationGrantStore", lambda owner: owner)
    monkeypatch.setattr(conversation_access, "get_database", AsyncMock(return_value=store))
    monkeypatch.setattr(runtime_partition.settings, "RUNTIME_SCOPE_PARTITIONING_ENABLED", True)
    monkeypatch.setattr(conversations, "get_active_agent_catalog_entry", AsyncMock())
    monkeypatch.setattr(conversations.ConversationService, "get_attention_status", AsyncMock(return_value=None))

    # Provider verification and admin checks are outside this test; the fake
    # resolver returns the HQ ancestry for the requested leaf, as Fabrikam does.
    async def _resolve(request: Request, current_user: AuthenticatedPrincipal, **_kwargs: Any):
        leaf = ScopeRef(
            provider=request.headers["x-agentflow-scope-provider"],
            scope_type=request.headers["x-agentflow-scope-type"],
            scope_id=request.headers["x-agentflow-scope-id"],
        )
        return leaf.provider, _path(leaf)

    monkeypatch.setattr(scope_selection, "resolve_verified_scope_selection", _resolve)
    monkeypatch.setattr(conversation_read_scope, "resolve_verified_scope_selection", _resolve)
    monkeypatch.setattr(scope_selection, "require_tenant_admin_principal", AsyncMock())
    monkeypatch.setattr(
        scope_selection, "resolve_budget_context", AsyncMock(return_value=_admin().runtime_budget_context)
    )

    async def effective_config(_self, *, provider, path):
        return EffectiveScopedConfig(
            provider=provider,
            path=path,
            config={},
            sources=(),
            resource_bindings=(),
            effective_resource_bindings=(),
            resource_binding_sources=(),
        )

    monkeypatch.setattr(execution_principal.ScopedConfigEffectiveService, "get_effective_config", effective_config)
    clear_context()
    yield store
    clear_context()


@pytest.fixture
def partition_client(monkeypatch: pytest.MonkeyPatch) -> TestClient:
    admin = _admin()

    async def _authenticated() -> AuthenticatedPrincipal:
        # Mirrors the middleware: authentication rebinds the unscoped principal.
        set_auth_principal(admin)
        set_current_tenant(_TENANT)
        return admin

    async def _authenticated_call(*_args: Any, **_kwargs: Any) -> AuthenticatedPrincipal:
        return await _authenticated()

    monkeypatch.setattr(execution_principal, "get_current_principal", _authenticated_call)
    app = FastAPI()
    app.include_router(conversations.router)
    app.dependency_overrides[conversations.get_current_principal] = _authenticated
    return TestClient(app)


async def _chat_continues(conversation_id: str, leaf: ScopeRef) -> ConversationData:
    """Run chat's own principal resolution and conversation lookup for ``leaf``."""
    request = Request(
        {
            "type": "http",
            "method": "POST",
            "path": f"/api/v1/agents/{_AGENT_ID}/chat",
            "headers": [(key.lower().encode(), value.encode()) for key, value in _headers(leaf).items()],
        }
    )
    principal = await execution_principal.get_execution_principal(request, _admin())
    execution._set_resolved_request_tool_context(current_user=principal, credentials=None, is_tenant_admin=True)  # noqa: SLF001
    result = await execution.resolve_or_create_conversation(  # noqa: SLF001
        requested_conversation_id=conversation_id,
        current_user=principal,
        agent_id=_AGENT_ID,
        origin_type="embedded_chat",
    )
    return result.conversation


async def test_scoped_admin_creates_then_chats_in_one_partition(
    store: _PartitionedConversationStore, partition_client: TestClient
) -> None:
    response = partition_client.post(
        "/conversations",
        headers=_headers(_EAST_RIVER),
        json={"agent_id": _AGENT_ID, "origin_type": "embedded_chat", "origin_metadata": {"surface": "admin"}},
    )

    assert response.status_code == 200, response.text
    conversation_id = response.json()["conversation"]["id"]
    assert store.rows[conversation_id].scope_partition_key == _partition(_EAST_RIVER)

    clear_context()
    continued = await _chat_continues(conversation_id, _EAST_RIVER)
    assert continued.id == conversation_id

    clear_context()
    with pytest.raises(HTTPException) as sibling_chat:
        await _chat_continues(conversation_id, _NORTH_LOOP)
    assert sibling_chat.value.status_code == 404


async def test_sibling_account_cannot_list_or_read_the_conversation(
    store: _PartitionedConversationStore, partition_client: TestClient
) -> None:
    body = {"agent_id": _AGENT_ID, "origin_type": "embedded_chat"}
    east = partition_client.post("/conversations", headers=_headers(_EAST_RIVER), json=body).json()["conversation"][
        "id"
    ]
    north = partition_client.post("/conversations", headers=_headers(_NORTH_LOOP), json=body).json()["conversation"][
        "id"
    ]

    east_list = partition_client.get("/conversations", headers=_headers(_EAST_RIVER))
    north_list = partition_client.get("/conversations", headers=_headers(_NORTH_LOOP))

    assert east_list.status_code == 200, east_list.text
    assert [row["id"] for row in east_list.json()["conversations"]] == [east]
    assert [row["id"] for row in north_list.json()["conversations"]] == [north]
    assert partition_client.get(f"/conversations/{east}", headers=_headers(_EAST_RIVER)).status_code == 200
    denied = partition_client.get(f"/conversations/{east}", headers=_headers(_NORTH_LOOP))
    assert denied.status_code == 404
    assert denied.json() == {"detail": "Conversation not found"}


async def test_conversation_apis_stay_unpartitioned_while_activation_is_off(
    store: _PartitionedConversationStore, partition_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(runtime_partition.settings, "RUNTIME_SCOPE_PARTITIONING_ENABLED", False)
    monkeypatch.setattr(execution_principal.config_settings, "RUNTIME_SCOPE_PARTITIONING_ENABLED", False)

    response = partition_client.post(
        "/conversations", headers=_headers(_EAST_RIVER), json={"agent_id": _AGENT_ID, "origin_type": "embedded_chat"}
    )

    assert response.status_code == 200, response.text
    assert store.rows[response.json()["conversation"]["id"]].scope_partition_key is None


async def test_hq_personal_chat_remains_readable_in_its_own_partition(
    store: _PartitionedConversationStore, partition_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace

    monkeypatch.setattr(conversation_read_scope.settings, "AGENTFLOW_SCOPE_DIRECTORY_PROVIDER", "fabrikam")
    monkeypatch.setattr(
        conversation_read_scope.plugin_registry,
        "get_scope_directory_provider",
        lambda _: SimpleNamespace(list_scope_options=AsyncMock(return_value=[_path(_EAST_RIVER).segments[-1]])),
    )
    created = partition_client.post(
        "/conversations", headers=_headers(_HQ), json={"agent_id": _AGENT_ID, "origin_type": "embedded_chat"}
    )
    assert created.status_code == 200, created.text
    id = created.json()["conversation"]["id"]
    assert store.rows[id].scope_partition_key == _partition(_HQ)

    page = partition_client.get("/conversations", headers=_headers(_HQ))
    assert page.status_code == 200, page.text
    assert [row["id"] for row in page.json()["conversations"]] == [id]
    metadata = partition_client.get(f"/conversations/{id}", headers=_headers(_HQ))
    assert metadata.status_code == 200, metadata.text
    assert metadata.json()["id"] == id
