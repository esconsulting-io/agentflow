from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

from fastapi import HTTPException
import pytest

import app.endpoints.conversations as conversations_endpoint
from app.endpoints.conversations import ConversationCreateRequest
from app.endpoints.execution import _conversation_creation_payload_from_request
from app.endpoints.shared import BaseAgentRequest, ConversationAccessPolicy, conversation_access_policy_to_grants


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


@pytest.mark.asyncio
async def test_create_conversation_defaults_to_main_agent_db_id(monkeypatch) -> None:
    require_main_agent = AsyncMock(return_value=SimpleNamespace(_db_agent_id="main-agent-db-id"))
    get_agent_by_id = AsyncMock()
    create_conversation = AsyncMock(
        return_value=SimpleNamespace(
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
        current_user=SimpleNamespace(auth0_user_id="auth0|alice"),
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
            current_user=SimpleNamespace(auth0_user_id="auth0|alice"),
        )

    assert exc.value.status_code == 503
    require_main_agent.assert_awaited_once_with()
    create_conversation.assert_not_awaited()


@pytest.mark.asyncio
async def test_create_conversation_accepts_explicit_agent_id_before_persisting(monkeypatch) -> None:
    get_agent_by_id = AsyncMock(return_value=SimpleNamespace(id="agent-db-id"))
    create_conversation = AsyncMock(
        return_value=SimpleNamespace(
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
        current_user=SimpleNamespace(auth0_user_id="auth0|alice"),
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
            current_user=SimpleNamespace(auth0_user_id="auth0|alice"),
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
            SimpleNamespace(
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
        current_user=SimpleNamespace(auth0_user_id="auth0|alice"),
    )

    require_main_agent.assert_awaited_once_with()
    get_agent_by_id.assert_not_awaited()
    get_or_create.assert_awaited_once()
    assert get_or_create.await_args.kwargs["agent_id"] == "main-agent-db-id"
    assert response.conversation.agent_id == "main-agent-db-id"


@pytest.mark.asyncio
async def test_list_all_conversations_validates_agent_id_filter(monkeypatch) -> None:
    get_agent_by_id = AsyncMock(return_value=SimpleNamespace(id="agent-db-id"))
    list_conversations = AsyncMock(return_value=[])
    count_conversations = AsyncMock(return_value=0)
    monkeypatch.setattr(conversations_endpoint, "get_agent_by_id", get_agent_by_id)
    monkeypatch.setattr(conversations_endpoint, "_require_conversation_api_access", lambda _user: None)
    monkeypatch.setattr(conversations_endpoint.ConversationService, "list_conversations", list_conversations)
    monkeypatch.setattr(conversations_endpoint.ConversationService, "count_conversations", count_conversations)

    response = await conversations_endpoint.list_all_conversations(
        current_user=SimpleNamespace(auth0_user_id="auth0|alice"),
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
    )

    get_agent_by_id.assert_awaited_once_with("agent-db-id")
    assert list_conversations.await_args.kwargs["agent_id"] == "agent-db-id"
    assert count_conversations.await_args.kwargs["agent_id"] == "agent-db-id"
    assert response.total == 0


@pytest.mark.asyncio
async def test_list_all_conversations_accepts_multiple_origin_type_filter(monkeypatch) -> None:
    list_conversations = AsyncMock(return_value=[])
    count_conversations = AsyncMock(return_value=0)
    monkeypatch.setattr(conversations_endpoint, "_require_conversation_api_access", lambda _user: None)
    monkeypatch.setattr(conversations_endpoint.ConversationService, "list_conversations", list_conversations)
    monkeypatch.setattr(conversations_endpoint.ConversationService, "count_conversations", count_conversations)

    response = await conversations_endpoint.list_all_conversations(
        current_user=SimpleNamespace(auth0_user_id="auth0|alice"),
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
    )

    assert list_conversations.await_args.kwargs["origin_type"] == "user_chat,workflow_chat"
    assert count_conversations.await_args.kwargs["origin_type"] == "user_chat,workflow_chat"
    assert response.total == 0


@pytest.mark.asyncio
async def test_list_all_conversations_rejects_invalid_origin_type_filter(monkeypatch) -> None:
    monkeypatch.setattr(conversations_endpoint, "_require_conversation_api_access", lambda _user: None)

    with pytest.raises(HTTPException) as exc_info:
        await conversations_endpoint.list_all_conversations(
            current_user=SimpleNamespace(auth0_user_id="auth0|alice"),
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
        )

    assert exc_info.value.status_code == 400
    assert exc_info.value.detail == "Unsupported origin_type: legacy"


@pytest.mark.asyncio
async def test_agent_conversation_list_validates_agent_id_filter(monkeypatch) -> None:
    get_agent_by_id = AsyncMock(return_value=SimpleNamespace(id="agent-db-id"))
    list_conversations = AsyncMock(return_value=[])
    count_conversations = AsyncMock(return_value=0)
    monkeypatch.setattr(conversations_endpoint, "get_agent_by_id", get_agent_by_id)
    monkeypatch.setattr(conversations_endpoint.ConversationService, "list_conversations", list_conversations)
    monkeypatch.setattr(conversations_endpoint.ConversationService, "count_conversations", count_conversations)

    response = await conversations_endpoint.list_conversations(
        limit=50,
        offset=0,
        current_user=SimpleNamespace(auth0_user_id="auth0|alice"),
        agent_id="agent-db-id",
        include_total=True,
        attention_status=None,
    )

    get_agent_by_id.assert_awaited_once_with("agent-db-id")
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
