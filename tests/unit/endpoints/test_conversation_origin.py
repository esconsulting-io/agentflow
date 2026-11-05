from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import ANY, AsyncMock, Mock
from uuid import uuid4

from fastapi import HTTPException
from pydantic import ValidationError
import pytest

import app.endpoints.conversations as conversations_endpoint
from app.endpoints.conversations import ConversationCreateRequest
from app.endpoints.execution import _conversation_creation_payload_from_request
from app.endpoints.shared import (
    BaseAgentRequest,
    ConversationAccessPolicy,
    ToolCallRequest,
    conversation_access_policy_to_grants,
)
from framework.database.base import ConversationData, validate_conversation_origin_type_filter
from framework.models.enums import AGENT_CHAT_ORIGIN_TYPE


@pytest.mark.parametrize(
    ("request_model", "required"),
    [
        (BaseAgentRequest, {"message": "Design an artifact", "conversation_id": "conv_1", "message_id": "msg_1"}),
        (ToolCallRequest, {"arguments": {}}),
        (ConversationCreateRequest, {"agent_id": "agent_1"}),
    ],
)
def test_authoring_origin_metadata_obeys_catalog_limits_before_conversation_creation(request_model, required) -> None:
    context = {"label": "L" * 255, "description": "📊" * 1024}
    metadata = {"surface": "artifacts_settings", "custom_artifact_authoring": context}
    request = request_model(**required, origin_metadata=metadata)
    assert request.origin_metadata == metadata

    for field, maximum in (("label", 255), ("description", 1024)):
        with pytest.raises(ValidationError) as exc:
            request_model(
                **required,
                origin_metadata={**metadata, "custom_artifact_authoring": {**context, field: "x" * (maximum + 1)}},
            )
        error = exc.value.errors()[0]
        assert error["loc"] == ("origin_metadata", "custom_artifact_authoring", field)
        assert error["type"] == "string_too_long"
        assert error["ctx"] == {"max_length": maximum}


@pytest.fixture(autouse=True)
def isolated_conversation_read_session(monkeypatch):
    @asynccontextmanager
    async def session_factory():
        yield AsyncMock()

    monkeypatch.setattr(
        conversations_endpoint,
        "get_database",
        AsyncMock(return_value=SimpleNamespace(async_session_factory=session_factory)),
    )


def test_creation_payload_uses_explicit_origin_columns() -> None:
    request = BaseAgentRequest(
        message="hello",
        conversation_id="conv_1",
        message_id="msg_1",
        origin_type="embedded_chat",
        origin_id="006_opportunity",
        origin_metadata={
            "record_type": "opportunity",
            "record_id": "006_opportunity",
            "record_name": "Big Renewal",
        },
        context_refs=[
            {
                "ref_system": "syncly",
                "ref_type": "opportunity",
                "ref_id": "006_opportunity",
                "label": "Big Renewal",
                "metadata": {"stage": "Renewal"},
            }
        ],
    )

    metadata, origin_type, origin_id, origin_metadata, access_grants, context_refs = (
        _conversation_creation_payload_from_request(
            request,
            default_origin_type="user_chat",
        )
    )

    assert origin_type == "embedded_chat"
    assert origin_id == "006_opportunity"
    assert origin_metadata == {
        "record_type": "opportunity",
        "record_id": "006_opportunity",
        "record_name": "Big Renewal",
    }
    assert metadata["auto_created"] is True
    assert access_grants == []
    assert context_refs == [
        {
            "ref_system": "syncly",
            "ref_type": "opportunity",
            "ref_id": "006_opportunity",
            "label": "Big Renewal",
            "metadata": {"stage": "Renewal"},
        }
    ]


def test_creation_payload_forced_origin_ignores_client_origin_fields() -> None:
    request = BaseAgentRequest(
        message="hello",
        message_id="msg_1",
        origin_type="user_chat",
        origin_id="client-origin-id",
        origin_metadata={"surface": "playground"},
    )
    experiment_id = str(uuid4())

    _, origin_type, origin_id, origin_metadata, _, _ = _conversation_creation_payload_from_request(
        request,
        default_origin_type="user_chat",
        default_surface="playground",
        origin_override=("experiment", experiment_id, {"eval_environment": "demo"}),
    )

    assert (origin_type, origin_id) == ("experiment", experiment_id)
    assert origin_metadata == {"eval_environment": "demo", "surface": "playground"}


def test_client_cannot_submit_experiment_origin() -> None:
    with pytest.raises(ValidationError, match="reserved for internal experiments"):
        BaseAgentRequest(message="hello", message_id="msg_1", origin_type="experiment")


@pytest.mark.asyncio
async def test_create_conversation_defaults_to_main_agent_db_id(monkeypatch) -> None:
    require_main_agent = AsyncMock(return_value=SimpleNamespace(_db_agent_id="main-agent-db-id"))
    get_agent_by_id = AsyncMock()
    create_conversation = AsyncMock(
        return_value=ConversationData(
            id="conv_123",
            title="New Conversation",
            agent_id="main-agent-db-id",
            owner_user_id="auth0|alice",
            created_at=datetime(2026, 1, 1, 0, 0, 0),
            updated_at=datetime(2026, 1, 1, 0, 0, 0),
            is_active=True,
            metadata={},
        )
    )
    monkeypatch.setattr(conversations_endpoint, "require_main_agent", require_main_agent)
    monkeypatch.setattr(conversations_endpoint, "get_agent_by_id", get_agent_by_id)
    monkeypatch.setattr(conversations_endpoint.ConversationService, "create_conversation", create_conversation)

    response = await conversations_endpoint.create_conversation(
        ConversationCreateRequest(),
        current_user=SimpleNamespace(user_id="auth0|alice"),
    )

    require_main_agent.assert_awaited_once_with()
    get_agent_by_id.assert_not_awaited()
    create_conversation.assert_awaited_once()
    assert create_conversation.await_args.kwargs["agent_id"] == "main-agent-db-id"
    assert response.conversation.agent_id == "main-agent-db-id"


@pytest.mark.asyncio
async def test_create_conversation_rejects_missing_default_agent_db_id(monkeypatch) -> None:
    require_main_agent = AsyncMock(return_value=SimpleNamespace(name="MainAgent"))
    create_conversation = AsyncMock()
    monkeypatch.setattr(conversations_endpoint, "require_main_agent", require_main_agent)
    monkeypatch.setattr(conversations_endpoint.ConversationService, "create_conversation", create_conversation)

    with pytest.raises(HTTPException) as exc:
        await conversations_endpoint.create_conversation(
            ConversationCreateRequest(),
            current_user=SimpleNamespace(user_id="auth0|alice"),
        )

    assert exc.value.status_code == 503
    require_main_agent.assert_awaited_once_with()
    create_conversation.assert_not_awaited()


@pytest.mark.asyncio
async def test_create_conversation_accepts_explicit_agent_id_before_persisting(monkeypatch) -> None:
    get_agent_by_id = AsyncMock(return_value=SimpleNamespace(id="agent-db-id"))
    create_conversation = AsyncMock(
        return_value=ConversationData(
            id="conv_123",
            title="New Conversation",
            agent_id="agent-db-id",
            owner_user_id="auth0|alice",
            created_at=datetime(2026, 1, 1, 0, 0, 0),
            updated_at=datetime(2026, 1, 1, 0, 0, 0),
            is_active=True,
            metadata={},
        )
    )
    monkeypatch.setattr(conversations_endpoint, "get_agent_by_id", get_agent_by_id)
    monkeypatch.setattr(conversations_endpoint.ConversationService, "create_conversation", create_conversation)

    response = await conversations_endpoint.create_conversation(
        ConversationCreateRequest(agent_id="agent-db-id"),
        current_user=SimpleNamespace(user_id="auth0|alice"),
    )

    get_agent_by_id.assert_awaited_once_with("agent-db-id")
    create_conversation.assert_awaited_once()
    assert create_conversation.await_args.kwargs["agent_id"] == "agent-db-id"
    assert response.conversation.agent_id == "agent-db-id"


@pytest.mark.asyncio
async def test_create_conversation_rejects_agent_name_before_persisting(monkeypatch) -> None:
    get_agent_by_id = AsyncMock(side_effect=HTTPException(status_code=404, detail="Agent not found"))
    create_conversation = AsyncMock()
    monkeypatch.setattr(conversations_endpoint, "get_agent_by_id", get_agent_by_id)
    monkeypatch.setattr(conversations_endpoint.ConversationService, "create_conversation", create_conversation)

    with pytest.raises(HTTPException) as exc:
        await conversations_endpoint.create_conversation(
            ConversationCreateRequest(agent_id="MainAgent"),
            current_user=SimpleNamespace(user_id="auth0|alice"),
        )

    assert exc.value.status_code == 404
    get_agent_by_id.assert_awaited_once_with("MainAgent")
    create_conversation.assert_not_awaited()


@pytest.mark.asyncio
async def test_create_conversation_uses_default_agent_id_for_origin_dedupe(monkeypatch) -> None:
    require_main_agent = AsyncMock(return_value=SimpleNamespace(_db_agent_id="main-agent-db-id"))
    get_agent_by_id = AsyncMock()
    get_or_create = AsyncMock(
        return_value=(
            ConversationData(
                id="conv_123",
                title="New Conversation",
                agent_id="main-agent-db-id",
                owner_user_id="auth0|alice",
                created_at=datetime(2026, 1, 1, 0, 0, 0),
                updated_at=datetime(2026, 1, 1, 0, 0, 0),
                is_active=True,
                metadata={},
            ),
            True,
        )
    )
    monkeypatch.setattr(conversations_endpoint, "require_main_agent", require_main_agent)
    monkeypatch.setattr(conversations_endpoint, "get_agent_by_id", get_agent_by_id)
    monkeypatch.setattr(
        conversations_endpoint.ConversationService,
        "get_or_create_conversation_by_origin",
        get_or_create,
    )

    response = await conversations_endpoint.create_conversation(
        ConversationCreateRequest(
            origin_type="embedded_chat",
            origin_id="external-thread-1",
        ),
        current_user=SimpleNamespace(user_id="auth0|alice"),
    )

    require_main_agent.assert_awaited_once_with()
    get_agent_by_id.assert_not_awaited()
    get_or_create.assert_awaited_once()
    assert get_or_create.await_args.kwargs["agent_id"] == "main-agent-db-id"
    assert response.conversation.agent_id == "main-agent-db-id"


@pytest.mark.asyncio
async def test_list_all_conversations_validates_agent_id_filter(monkeypatch) -> None:
    get_active_agent_catalog_entry = AsyncMock(return_value=SimpleNamespace(id="agent-db-id"))
    list_conversations = AsyncMock(return_value=[])
    count_conversations = AsyncMock(return_value=0)
    monkeypatch.setattr(conversations_endpoint, "get_active_agent_catalog_entry", get_active_agent_catalog_entry)
    monkeypatch.setattr(conversations_endpoint, "_require_conversation_api_access", lambda _user: None)
    monkeypatch.setattr(conversations_endpoint.ConversationService, "list_conversations", list_conversations)
    monkeypatch.setattr(conversations_endpoint.ConversationService, "count_conversations", count_conversations)

    response = await conversations_endpoint.list_all_conversations(
        current_user=SimpleNamespace(user_id="auth0|alice"),
        limit=50,
        offset=0,
        agent_id="agent-db-id",
        scope="visible",
        origin_type=None,
        context_ref_system=None,
        context_ref_type=None,
        context_ref_id=None,
        context_ref_relationship=None,
        exclude_origin_type=None,
        attention_status=None,
        access_level=None,
        unread=None,
    )

    get_active_agent_catalog_entry.assert_awaited_once_with("agent-db-id", session=ANY)
    assert list_conversations.await_args.kwargs["agent_id"] == "agent-db-id"
    assert count_conversations.await_args.kwargs["agent_id"] == "agent-db-id"
    assert list_conversations.await_args.kwargs["exclude_origin_type"] == "experiment"
    assert count_conversations.await_args.kwargs["exclude_origin_type"] == "experiment"
    assert response.total == 0


@pytest.mark.asyncio
async def test_agent_conversation_titles_hide_experiments(monkeypatch) -> None:
    list_conversations = AsyncMock(return_value=[SimpleNamespace(id="conv_1", title="Visible")])
    monkeypatch.setattr(conversations_endpoint.ConversationService, "list_conversations", list_conversations)

    response = await conversations_endpoint.get_all_conversation_titles(
        current_user=SimpleNamespace(user_id="auth0|alice"),
    )

    assert response == {"titles": {"conv_1": "Visible"}}
    list_conversations.assert_awaited_once_with(
        user_id="auth0|alice",
        limit=1000,
        offset=0,
        exclude_origin_type="experiment",
    )


@pytest.mark.asyncio
async def test_list_all_conversations_accepts_multiple_origin_type_filter(monkeypatch) -> None:
    list_conversations = AsyncMock(return_value=[])
    count_conversations = AsyncMock(return_value=0)
    monkeypatch.setattr(conversations_endpoint, "_require_conversation_api_access", lambda _user: None)
    monkeypatch.setattr(conversations_endpoint.ConversationService, "list_conversations", list_conversations)
    monkeypatch.setattr(conversations_endpoint.ConversationService, "count_conversations", count_conversations)

    response = await conversations_endpoint.list_all_conversations(
        current_user=SimpleNamespace(user_id="auth0|alice"),
        limit=50,
        offset=0,
        agent_id=None,
        scope="visible",
        origin_type="user_chat,workflow_chat",
        context_ref_system=None,
        context_ref_type=None,
        context_ref_id=None,
        context_ref_relationship=None,
        exclude_origin_type=None,
        attention_status=None,
        access_level=None,
        unread=None,
    )

    assert list_conversations.await_args.kwargs["origin_type"] == "user_chat,workflow_chat"
    assert count_conversations.await_args.kwargs["origin_type"] == "user_chat,workflow_chat"
    assert response.total == 0


@pytest.mark.asyncio
async def test_list_all_conversations_forwards_read_state_filters(monkeypatch) -> None:
    list_conversations = AsyncMock(return_value=[])
    count_conversations = AsyncMock(return_value=0)
    monkeypatch.setattr(conversations_endpoint, "_require_conversation_api_access", lambda _user: None)
    monkeypatch.setattr(conversations_endpoint.ConversationService, "list_conversations", list_conversations)
    monkeypatch.setattr(conversations_endpoint.ConversationService, "count_conversations", count_conversations)

    await conversations_endpoint.list_all_conversations(
        current_user=SimpleNamespace(user_id="auth0|alice"),
        limit=50,
        offset=0,
        agent_id=None,
        scope="visible",
        origin_type="user_chat,workflow_chat",
        context_ref_system=None,
        context_ref_type=None,
        context_ref_id=None,
        context_ref_relationship=None,
        exclude_origin_type=None,
        attention_status=None,
        access_level="viewer",
        unread=True,
    )

    assert list_conversations.await_args.kwargs["access_level"] == "viewer"
    assert list_conversations.await_args.kwargs["unread"] is True
    assert list_conversations.await_args.kwargs["viewer_user_id"] == "auth0|alice"
    assert count_conversations.await_args.kwargs["access_level"] == "viewer"
    assert count_conversations.await_args.kwargs["unread"] is True
    assert count_conversations.await_args.kwargs["viewer_user_id"] == "auth0|alice"


@pytest.mark.asyncio
async def test_count_conversation_inbox_returns_aggregate_buckets(monkeypatch) -> None:
    require_user_scope = Mock()
    count_conversation_inbox = AsyncMock(
        return_value={
            "all": 12,
            "read": 8,
            "unread": 4,
            "needs_approval": 1,
            "needs_reply": 2,
            "needs_review": 3,
        }
    )
    monkeypatch.setattr(conversations_endpoint, "_require_conversation_api_access", require_user_scope)
    monkeypatch.setattr(
        conversations_endpoint.ConversationService,
        "count_conversation_inbox",
        count_conversation_inbox,
    )

    response = await conversations_endpoint.count_conversation_inbox(
        current_user=SimpleNamespace(user_id="auth0|alice"),
        agent_id=None,
        scope="visible",
        origin_type="user_chat,workflow_chat",
        context_ref_system=None,
        context_ref_type=None,
        context_ref_id=None,
        context_ref_relationship=None,
        exclude_origin_type="workflow_chat",
        access_level="owner",
        unread=None,
    )

    assert response.model_dump() == {
        "all": 12,
        "read": 8,
        "unread": 4,
        "needs_approval": 1,
        "needs_reply": 2,
        "needs_review": 3,
    }
    require_user_scope.assert_called_once()
    count_conversation_inbox.assert_awaited_once_with(
        user_id="auth0|alice",
        agent_id=None,
        origin_type="user_chat,workflow_chat",
        context_ref_filter=None,
        exclude_origin_type="workflow_chat",
        attention_user_id="auth0|alice",
        access_level="owner",
        unread=None,
        viewer_user_id="auth0|alice",
        session=ANY,
    )


@pytest.mark.asyncio
async def test_count_conversation_inbox_rejects_unread_filter(monkeypatch) -> None:
    count_conversation_inbox = AsyncMock()
    monkeypatch.setattr(conversations_endpoint, "_require_conversation_api_access", lambda _user: None)
    monkeypatch.setattr(
        conversations_endpoint.ConversationService,
        "count_conversation_inbox",
        count_conversation_inbox,
    )

    with pytest.raises(HTTPException) as exc:
        await conversations_endpoint.count_conversation_inbox(
            current_user=SimpleNamespace(user_id="auth0|alice"),
            agent_id=None,
            scope="visible",
            origin_type=None,
            context_ref_system=None,
            context_ref_type=None,
            context_ref_id=None,
            context_ref_relationship=None,
            exclude_origin_type=None,
            access_level=None,
            unread=True,
        )

    assert exc.value.status_code == 400
    assert exc.value.detail == "unread filter is not supported for aggregate conversation counts"
    count_conversation_inbox.assert_not_awaited()


@pytest.mark.asyncio
async def test_count_conversation_inbox_rejects_invalid_excluded_origin_type(monkeypatch) -> None:
    count_conversation_inbox = AsyncMock()
    monkeypatch.setattr(conversations_endpoint, "_require_conversation_api_access", lambda _user: None)
    monkeypatch.setattr(
        conversations_endpoint.ConversationService,
        "count_conversation_inbox",
        count_conversation_inbox,
    )

    with pytest.raises(HTTPException) as exc:
        await conversations_endpoint.count_conversation_inbox(
            current_user=SimpleNamespace(user_id="auth0|alice"),
            agent_id=None,
            scope="visible",
            origin_type="user_chat",
            context_ref_system=None,
            context_ref_type=None,
            context_ref_id=None,
            context_ref_relationship=None,
            exclude_origin_type="workflow_chat, legacy",
            access_level=None,
            unread=None,
        )

    assert exc.value.status_code == 400
    assert exc.value.detail == "'exclude_origin_type' cannot include leading or trailing whitespace"
    count_conversation_inbox.assert_not_awaited()


@pytest.mark.asyncio
async def test_count_conversation_inbox_service_validation_errors_return_400(monkeypatch) -> None:
    monkeypatch.setattr(conversations_endpoint, "_require_conversation_api_access", lambda _user: None)
    monkeypatch.setattr(
        conversations_endpoint.ConversationService,
        "count_conversation_inbox",
        AsyncMock(side_effect=ValueError("Unsupported conversation access level: admin")),
    )

    with pytest.raises(HTTPException) as exc:
        await conversations_endpoint.count_conversation_inbox(
            current_user=SimpleNamespace(user_id="auth0|alice"),
            agent_id=None,
            scope="visible",
            origin_type=None,
            context_ref_system=None,
            context_ref_type=None,
            context_ref_id=None,
            context_ref_relationship=None,
            exclude_origin_type=None,
            access_level="admin",
            unread=None,
        )

    assert exc.value.status_code == 400
    assert exc.value.detail == "Unsupported conversation access level: admin"


@pytest.mark.asyncio
async def test_count_conversation_inbox_tenant_scope_requires_tenant_guard(monkeypatch) -> None:
    require_tenant_scope = AsyncMock()
    require_user_scope = Mock()
    count_conversation_inbox = AsyncMock(
        return_value={
            "all": 0,
            "read": 0,
            "unread": 0,
            "needs_approval": 0,
            "needs_reply": 0,
            "needs_review": 0,
        }
    )
    monkeypatch.setattr(conversations_endpoint, "_require_tenant_scope_conversation_access", require_tenant_scope)
    monkeypatch.setattr(conversations_endpoint, "_require_conversation_api_access", require_user_scope)
    monkeypatch.setattr(
        conversations_endpoint.ConversationService,
        "count_conversation_inbox",
        count_conversation_inbox,
    )

    await conversations_endpoint.count_conversation_inbox(
        current_user=SimpleNamespace(user_id="auth0|alice"),
        agent_id=None,
        scope="tenant",
        origin_type=None,
        context_ref_system=None,
        context_ref_type=None,
        context_ref_id=None,
        context_ref_relationship=None,
        exclude_origin_type=None,
        access_level=None,
        unread=None,
    )

    require_tenant_scope.assert_awaited_once()
    require_user_scope.assert_not_called()
    count_conversation_inbox.assert_awaited_once_with(
        user_id=None,
        agent_id=None,
        origin_type=None,
        context_ref_filter=None,
        exclude_origin_type="experiment",
        attention_user_id="auth0|alice",
        access_level=None,
        unread=None,
        viewer_user_id="auth0|alice",
        session=ANY,
    )


def test_conversation_counts_response_rejects_extra_fields() -> None:
    with pytest.raises(ValidationError):
        conversations_endpoint.ConversationCountsResponse(
            all=1,
            read=1,
            unread=0,
            needs_approval=0,
            needs_reply=0,
            needs_review=0,
            stale=99,
        )


@pytest.mark.asyncio
async def test_list_all_conversations_rejects_invalid_origin_type_filter(monkeypatch) -> None:
    monkeypatch.setattr(conversations_endpoint, "_require_conversation_api_access", lambda _user: None)

    with pytest.raises(HTTPException) as exc_info:
        await conversations_endpoint.list_all_conversations(
            current_user=SimpleNamespace(user_id="auth0|alice"),
            limit=50,
            offset=0,
            agent_id=None,
            scope="visible",
            origin_type="user_chat,legacy",
            context_ref_system=None,
            context_ref_type=None,
            context_ref_id=None,
            context_ref_relationship=None,
            exclude_origin_type=None,
            attention_status=None,
            access_level=None,
            unread=None,
        )

    assert exc_info.value.status_code == 400
    assert exc_info.value.detail == "Unsupported origin_type: legacy"


@pytest.mark.asyncio
async def test_list_all_conversations_rejects_invalid_excluded_origin_type(monkeypatch) -> None:
    monkeypatch.setattr(conversations_endpoint, "_require_conversation_api_access", lambda _user: None)

    with pytest.raises(HTTPException) as exc_info:
        await conversations_endpoint.list_all_conversations(
            current_user=SimpleNamespace(user_id="auth0|alice"),
            limit=50,
            offset=0,
            agent_id=None,
            scope="visible",
            origin_type="user_chat",
            context_ref_system=None,
            context_ref_type=None,
            context_ref_id=None,
            context_ref_relationship=None,
            exclude_origin_type="workflow_chat, legacy",
            attention_status=None,
            access_level=None,
            unread=None,
        )

    assert exc_info.value.status_code == 400
    assert exc_info.value.detail == "'exclude_origin_type' cannot include leading or trailing whitespace"


@pytest.mark.asyncio
async def test_agent_conversation_list_validates_agent_id_filter(monkeypatch) -> None:
    get_active_agent_catalog_entry = AsyncMock(return_value=SimpleNamespace(id="agent-db-id"))
    list_conversations = AsyncMock(return_value=[])
    count_conversations = AsyncMock(return_value=0)
    monkeypatch.setattr(conversations_endpoint, "get_active_agent_catalog_entry", get_active_agent_catalog_entry)
    monkeypatch.setattr(conversations_endpoint.ConversationService, "list_conversations", list_conversations)
    monkeypatch.setattr(conversations_endpoint.ConversationService, "count_conversations", count_conversations)

    response = await conversations_endpoint.list_conversations(
        limit=50,
        offset=0,
        current_user=SimpleNamespace(user_id="auth0|alice"),
        agent_id="agent-db-id",
        include_total=True,
        attention_status=None,
    )

    get_active_agent_catalog_entry.assert_awaited_once_with("agent-db-id", session=ANY)
    assert list_conversations.await_args.kwargs["agent_id"] == "agent-db-id"
    assert count_conversations.await_args.kwargs["agent_id"] == "agent-db-id"
    assert response.total == 0


def test_base_agent_request_rejects_legacy_context_ref_shape() -> None:
    with pytest.raises(ValueError, match="unsupported keys"):
        BaseAgentRequest(
            message="hello",
            conversation_id="conv_1",
            message_id="msg_1",
            context_refs=[
                {
                    "system": "slack",
                    "type": "user",
                    "id": "U123",
                    "name": " Dana ",
                    "conversation_id": " D123 ",
                    "conversation_type": "direct_message",
                    "user_id": " U123 ",
                }
            ],
        )


def test_base_agent_request_accepts_canonical_context_ref_metadata() -> None:
    request = BaseAgentRequest(
        message="hello",
        conversation_id="conv_1",
        message_id="msg_1",
        context_refs=[
            {
                "ref_system": "slack",
                "ref_type": "user",
                "ref_id": "U123",
                "label": "Dana",
                "metadata": {
                    "conversation_id": "D123",
                    "conversation_type": "direct_message",
                    "user_id": "U123",
                },
            }
        ],
    )

    assert request.context_refs == [
        {
            "ref_system": "slack",
            "ref_type": "user",
            "ref_id": "U123",
            "label": "Dana",
            "metadata": {
                "conversation_id": "D123",
                "conversation_type": "direct_message",
                "user_id": "U123",
            },
        }
    ]


def test_base_agent_request_rejects_context_ref_values_requiring_whitespace_repair() -> None:
    with pytest.raises(ValueError, match="cannot include leading or trailing whitespace"):
        BaseAgentRequest(
            message="hello",
            conversation_id="conv_1",
            message_id="msg_1",
            context_refs=[{"ref_system": "syncly", "ref_type": " contact ", "ref_id": "001"}],
        )


def test_base_agent_request_rejects_origin_values_requiring_whitespace_repair() -> None:
    with pytest.raises(ValueError, match="'origin_id' cannot include leading or trailing whitespace"):
        BaseAgentRequest(
            message="hello",
            conversation_id="conv_1",
            message_id="msg_1",
            origin_type="embedded_chat",
            origin_id=" 001_account ",
        )


def test_base_agent_request_rejects_raw_access_grants_field() -> None:
    with pytest.raises(ValueError, match="Extra inputs are not permitted"):
        BaseAgentRequest(
            message="hello",
            conversation_id="conv_1",
            message_id="msg_1",
            access_grants=[
                {
                    "grantee_type": "user",
                    "grantee_id": "auth0|other",
                    "access_level": "owner",
                }
            ],
        )


def test_create_conversation_request_rejects_raw_access_grants_field() -> None:
    with pytest.raises(ValueError, match="Extra inputs are not permitted"):
        ConversationCreateRequest(
            agent_id="agent_1",
            access_grants=[
                {
                    "grantee_type": "user",
                    "grantee_id": "auth0|other",
                    "access_level": "viewer",
                }
            ],
        )


def test_create_conversation_request_allows_omitted_agent_id() -> None:
    request = ConversationCreateRequest(origin_type="user_chat")

    assert request.agent_id is None
    assert request.origin_type == "user_chat"


def test_conversation_access_policy_translates_visibility_and_shares_to_grants() -> None:
    policy = ConversationAccessPolicy(
        visibility="tenant",
        shares=[
            {"user_id": "auth0|reader", "access_level": "viewer"},
            {"user_id": "auth0|editor", "access_level": "viewer"},
            {"user_id": "auth0|editor", "access_level": "editor"},
        ],
    )

    assert conversation_access_policy_to_grants(
        policy,
        tenant_grant_source="workflow_default",
        share_grant_source="workflow_config",
    ) == [
        {
            "grantee_type": "tenant",
            "grantee_id": "*",
            "access_level": "viewer",
            "grant_source": "workflow_default",
        },
        {
            "grantee_type": "user",
            "grantee_id": "auth0|reader",
            "access_level": "viewer",
            "grant_source": "workflow_config",
        },
        {
            "grantee_type": "user",
            "grantee_id": "auth0|editor",
            "access_level": "editor",
            "grant_source": "workflow_config",
        },
    ]


def test_base_agent_request_rejects_values_that_exceed_conversation_column_lengths() -> None:
    with pytest.raises(ValueError, match="'origin_id' cannot exceed 255 characters"):
        BaseAgentRequest(
            message="hello",
            conversation_id="conv_1",
            message_id="msg_1",
            origin_id="x" * 256,
        )

    with pytest.raises(ValueError, match="'context_refs.ref_type' cannot exceed 64 characters"):
        BaseAgentRequest(
            message="hello",
            conversation_id="conv_1",
            message_id="msg_1",
            context_refs=[{"ref_system": "syncly", "ref_type": "x" * 65, "ref_id": "001"}],
        )


def test_agent_chat_origin_type_passes_the_validation_that_admits_system_chat() -> None:
    """A headless agent run declares ``agent_chat`` on every surface a background
    ``system_chat`` job uses: the explicit conversation shell, the chat request
    that starts the turn, and the list/exclude origin filters. Rejection of an
    unknown origin type stays covered by the ``legacy`` cases in this module.
    """
    shell = ConversationCreateRequest(agent_id="agent_1", origin_type=AGENT_CHAT_ORIGIN_TYPE)
    assert shell.origin_type == "agent_chat"

    run_request = BaseAgentRequest(
        message="produce recommendations",
        conversation_id="conv_1",
        message_id="msg_1",
        origin_type=AGENT_CHAT_ORIGIN_TYPE,
        origin_id="recommendations:afp:v1:user:run_1",
    )
    assert run_request.origin_type == "agent_chat"

    assert validate_conversation_origin_type_filter(f"workflow_chat,{AGENT_CHAT_ORIGIN_TYPE}") == (
        "workflow_chat",
        AGENT_CHAT_ORIGIN_TYPE,
    )
    assert validate_conversation_origin_type_filter(AGENT_CHAT_ORIGIN_TYPE, field_name="exclude_origin_type") == (
        AGENT_CHAT_ORIGIN_TYPE,
    )

    # The unreleased spelling is not a compatibility alias on any wire surface.
    with pytest.raises(ValueError, match="'origin_type' must be one of"):
        ConversationCreateRequest(agent_id="agent_1", origin_type="agent_run")
    with pytest.raises(ValueError, match="'origin_type' must be one of"):
        BaseAgentRequest(message="produce recommendations", origin_type="agent_run")
    with pytest.raises(ValueError, match="Unsupported origin_type: agent_run"):
        validate_conversation_origin_type_filter("agent_run")


def test_create_conversation_request_rejects_invalid_origin_metadata_payloads() -> None:
    with pytest.raises(ValueError, match="'origin_type' must be one of"):
        ConversationCreateRequest(agent_id="agent_1", origin_type="legacy")

    with pytest.raises(ValueError, match="'metadata.notes' strings cannot exceed"):
        ConversationCreateRequest(agent_id="agent_1", metadata={"notes": "x" * 20_001})


def test_creation_payload_applies_default_surface_without_deriving_origin_from_session_context() -> None:
    request = BaseAgentRequest(
        message="summarize this account",
        conversation_id="conv_1",
        message_id="msg_1",
        session_context={
            "source": "sidebar",
            "page": {
                "page_id": "account-detail",
                "page_label": "Account Detail",
                "route": {
                    "path": "/accounts/001_account",
                    "params": {"uuid": "001_account"},
                },
            },
        },
    )

    metadata, origin_type, origin_id, origin_metadata, access_grants, context_refs = (
        _conversation_creation_payload_from_request(
            request,
            default_origin_type="user_chat",
            default_surface="playground",
        )
    )

    assert origin_type == "user_chat"
    assert origin_id is None
    assert origin_metadata == {"surface": "playground"}
    assert metadata["auto_created"] is True
    assert access_grants == []
    assert context_refs is None


def test_creation_payload_preserves_explicit_origin_metadata_when_adding_default_surface() -> None:
    request = BaseAgentRequest(
        message="summarize this account",
        conversation_id="conv_1",
        message_id="msg_1",
        origin_type="embedded_chat",
        origin_id="001_account",
        origin_metadata={
            "record_type": "account",
            "record_id": "001_account",
        },
    )

    metadata, origin_type, origin_id, origin_metadata, _, _ = _conversation_creation_payload_from_request(
        request,
        default_origin_type="user_chat",
        default_surface="sidebar",
    )

    assert origin_type == "embedded_chat"
    assert origin_id == "001_account"
    assert origin_metadata == {
        "record_type": "account",
        "record_id": "001_account",
        "surface": "sidebar",
    }
    assert metadata["auto_created"] is True
