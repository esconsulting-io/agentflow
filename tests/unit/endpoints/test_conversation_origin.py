from __future__ import annotations

import pytest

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
