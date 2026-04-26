"""
Tests for conversation endpoints.

Covers list, timeline, delete, update, and llm-format endpoints
with mocked ConversationService and database dependencies.
"""

from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import ANY, AsyncMock, patch

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
import pytest

from app.endpoints import conversations
from framework.middleware.auth0_middleware import Auth0User

pytestmark = [
    pytest.mark.core,
    pytest.mark.unit,
]


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _build_test_app(current_user_dependency):
    app = FastAPI()
    app.include_router(conversations.router)
    app.dependency_overrides[conversations.get_current_user] = current_user_dependency
    return app


def _test_user() -> Auth0User:
    return Auth0User(
        auth0_user_id="auth0|user_test",
        email="test@example.com",
        tenant_name="tenant-a",
        name="Test User",
    )


def _make_conversation(
    *,
    conversation_id: str = "conv_1",
    title: str = "Test Conversation",
    agent_id: str = "agent_1",
    user_id: str = "auth0|user_test",
    is_active: bool = True,
    metadata: dict | None = None,
    source: str | None = None,
    source_id: str | None = None,
    source_metadata: dict | None = None,
    last_read_at: datetime | None = None,
) -> SimpleNamespace:
    now = datetime.now(timezone.utc)
    return SimpleNamespace(
        id=conversation_id,
        title=title,
        agent_id=agent_id,
        user_id=user_id,
        is_active=is_active,
        metadata=metadata or {},
        created_at=now,
        updated_at=now,
        source=source,
        source_id=source_id,
        source_metadata=source_metadata,
        last_read_at=last_read_at,
    )


def _make_part(
    *,
    part_id: str,
    part_type: str = "user",
    seq: int = 0,
    content: str = "hello",
    call_id: str | None = None,
    parent_call_id: str | None = None,
    root_call_id: str | None = None,
    tool_name: str | None = None,
    status: str = "completed",
    input_data: dict | None = None,
    display_metadata: dict | None = None,
    enrichment_data: dict | None = None,
    extra_metadata: dict | None = None,
    feedback: str | None = None,
    feedback_updated_at: datetime | None = None,
) -> SimpleNamespace:
    now = datetime.now(timezone.utc)
    return SimpleNamespace(
        id=part_id,
        part_type=part_type,
        seq=seq,
        content=content,
        call_id=call_id,
        parent_call_id=parent_call_id,
        root_call_id=root_call_id,
        tool_name=tool_name,
        status=status,
        input_data=input_data or {},
        display_metadata=display_metadata or {},
        enrichment_data=enrichment_data,
        extra_metadata=extra_metadata or {},
        feedback=feedback,
        feedback_updated_at=feedback_updated_at,
        output_data=None,
        duration_ms=100,
        started_at=now,
        ended_at=now,
        completed_at=now,
    )


def _make_metric(*, call_id: str, custom_metrics: dict | None = None) -> SimpleNamespace:
    return SimpleNamespace(
        id="metric_1",
        conversation_id="conv_1",
        call_id=call_id,
        total_cost=0.01,
        duration_ms=500,
        custom_metrics=custom_metrics
        or {
            "primary_model": "openai/gpt-5.4",
            "primary_total_tokens": 100,
            "primary_context_window_size": 128000,
            "primary_context_usage_percentage": 0.08,
        },
    )


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


def test_list_all_conversations_returns_paginated_results():
    app = _build_test_app(_test_user)
    client = TestClient(app)

    convs = [
        _make_conversation(conversation_id="conv_1", title="First"),
        _make_conversation(conversation_id="conv_2", title="Second"),
    ]
    with patch.object(
        conversations.ConversationService,
        "list_conversations",
        new=AsyncMock(return_value=convs),
    ):
        response = client.get("/conversations", params={"limit": 10, "offset": 0})

    assert response.status_code == 200
    body = response.json()
    assert body["total"] == 2
    assert body["limit"] == 10
    assert body["offset"] == 0
    assert len(body["conversations"]) == 2
    assert body["conversations"][0]["id"] == "conv_1"
    assert body["conversations"][1]["title"] == "Second"


def test_get_conversation_returns_metadata_only():
    app = _build_test_app(_test_user)
    client = TestClient(app)

    conv = _make_conversation(
        conversation_id="conv_meta",
        title="Meta Conversation",
        metadata={"source": "sidebar"},
    )

    with (
        patch.object(
            conversations,
            "require_conversation_access",
            new=AsyncMock(return_value=None),
        ),
        patch.object(
            conversations.ConversationService,
            "get_conversation",
            new=AsyncMock(return_value=conv),
        ),
    ):
        response = client.get("/conversations/conv_meta")

    assert response.status_code == 200
    body = response.json()
    assert body["id"] == "conv_meta"
    assert body["title"] == "Meta Conversation"
    assert body["user_id"] == "auth0|user_test"
    assert body["is_active"] is True
    assert body["metadata"] == {"source": "sidebar"}
    assert "updated_at" in body
    assert "created_at" in body
    assert "messages" not in body


def test_get_conversation_returns_404_for_nonexistent():
    app = _build_test_app(_test_user)
    client = TestClient(app)

    with (
        patch.object(
            conversations,
            "require_conversation_access",
            new=AsyncMock(return_value=None),
        ),
        patch.object(
            conversations.ConversationService,
            "get_conversation",
            new=AsyncMock(return_value=None),
        ),
    ):
        response = client.get("/conversations/conv_missing")

    assert response.status_code == 404
    assert "not found" in response.json()["detail"]


def test_get_conversation_timeline_returns_correct_structure():
    app = _build_test_app(_test_user)
    client = TestClient(app)

    conv = _make_conversation(conversation_id="conv_t1")
    user_part = _make_part(part_id="p1", part_type="user", seq=0, content="Hi")
    feedback_updated_at = datetime.now(timezone.utc)
    agent_part = _make_part(
        part_id="p2",
        part_type="agent_text",
        seq=1,
        content="Hello!",
        feedback="thumbs_up",
        feedback_updated_at=feedback_updated_at,
    )

    metric = _make_metric(call_id="p2")

    mock_db = AsyncMock()
    mock_db.get_conversation_metrics = AsyncMock(return_value=[metric])
    mock_db.get_conversation_attachments = AsyncMock(return_value=[])

    with (
        patch.object(
            conversations,
            "require_conversation_access",
            new=AsyncMock(return_value=None),
        ),
        patch.object(
            conversations.ConversationService,
            "get_conversation",
            new=AsyncMock(return_value=conv),
        ),
        patch.object(
            conversations,
            "get_database",
            new=AsyncMock(return_value=mock_db),
        ),
        patch.object(
            conversations.ConversationService,
            "get_conversation_parts",
            new=AsyncMock(return_value=[user_part, agent_part]),
        ),
    ):
        response = client.get("/conversations/conv_t1/timeline")

    assert response.status_code == 200
    body = response.json()
    assert "conversation" in body
    assert body["conversation"]["id"] == "conv_t1"
    assert "messages" in body
    assistant_message = next(msg for msg in body["messages"] if msg["role"] == "assistant")
    assert assistant_message["feedback"] == "thumbs_up"
    assert assistant_message["feedback_updated_at"] == feedback_updated_at.isoformat()


def test_update_conversation_part_feedback_sets_assistant_feedback():
    app = _build_test_app(_test_user)
    client = TestClient(app)

    agent_part = _make_part(part_id="p_agent", part_type="agent_text", seq=1, content="Hello")
    updated_part = _make_part(
        part_id="p_agent",
        part_type="agent_text",
        seq=1,
        content="Hello",
        feedback="thumbs_down",
        feedback_updated_at=datetime(2026, 4, 24, 12, 0, tzinfo=timezone.utc),
    )
    mock_db = AsyncMock()
    mock_db.update_conversation_part = AsyncMock(return_value=updated_part)

    with (
        patch.object(conversations, "require_conversation_access", new=AsyncMock(return_value=None)),
        patch.object(
            conversations.ConversationService,
            "get_conversation_parts",
            new=AsyncMock(return_value=[agent_part]),
        ),
        patch.object(conversations, "get_database", new=AsyncMock(return_value=mock_db)),
    ):
        response = client.patch(
            "/conversations/conv_feedback/parts/p_agent/feedback",
            json={"feedback": "thumbs_down"},
        )

    assert response.status_code == 200
    body = response.json()
    assert body["success"] is True
    assert body["conversation_id"] == "conv_feedback"
    assert body["part_id"] == "p_agent"
    assert body["feedback"] == "thumbs_down"
    assert body["feedback_updated_at"] == updated_part.feedback_updated_at.isoformat()
    mock_db.update_conversation_part.assert_awaited_once_with(
        "p_agent",
        {
            "feedback": "thumbs_down",
            "feedback_updated_at": ANY,
        },
    )


def test_update_conversation_part_feedback_rejects_user_part():
    app = _build_test_app(_test_user)
    client = TestClient(app)

    user_part = _make_part(part_id="p_user", part_type="user", seq=0, content="Hi")
    mock_db = AsyncMock()

    with (
        patch.object(conversations, "require_conversation_access", new=AsyncMock(return_value=None)),
        patch.object(
            conversations.ConversationService,
            "get_conversation_parts",
            new=AsyncMock(return_value=[user_part]),
        ),
        patch.object(conversations, "get_database", new=AsyncMock(return_value=mock_db)),
    ):
        response = client.patch(
            "/conversations/conv_feedback/parts/p_user/feedback",
            json={"feedback": "thumbs_up"},
        )

    assert response.status_code == 400
    assert "assistant messages" in response.json()["detail"]
    mock_db.update_conversation_part.assert_not_awaited()


def test_update_conversation_part_feedback_rejects_non_visible_agent_part():
    app = _build_test_app(_test_user)
    client = TestClient(app)

    user_part = _make_part(part_id="p_user", part_type="user", seq=0, content="Hi")
    first_agent_part = _make_part(part_id="p_agent_first", part_type="agent_text", seq=1, content="Thinking")
    visible_agent_part = _make_part(part_id="p_agent_visible", part_type="agent_text", seq=2, content="Final answer")
    mock_db = AsyncMock()

    with (
        patch.object(conversations, "require_conversation_access", new=AsyncMock(return_value=None)),
        patch.object(
            conversations.ConversationService,
            "get_conversation_parts",
            new=AsyncMock(return_value=[user_part, first_agent_part, visible_agent_part]),
        ),
        patch.object(conversations, "get_database", new=AsyncMock(return_value=mock_db)),
    ):
        response = client.patch(
            "/conversations/conv_feedback/parts/p_agent_first/feedback",
            json={"feedback": "thumbs_up"},
        )

    assert response.status_code == 400
    assert "visible assistant messages" in response.json()["detail"]
    mock_db.update_conversation_part.assert_not_awaited()


def test_update_conversation_part_feedback_returns_404_for_missing_part():
    app = _build_test_app(_test_user)
    client = TestClient(app)

    agent_part = _make_part(part_id="p_agent", part_type="agent_text", seq=1, content="Hello")
    mock_db = AsyncMock()

    with (
        patch.object(conversations, "require_conversation_access", new=AsyncMock(return_value=None)),
        patch.object(
            conversations.ConversationService,
            "get_conversation_parts",
            new=AsyncMock(return_value=[agent_part]),
        ),
        patch.object(conversations, "get_database", new=AsyncMock(return_value=mock_db)),
    ):
        response = client.patch(
            "/conversations/conv_feedback/parts/p_missing/feedback",
            json={"feedback": "thumbs_up"},
        )

    assert response.status_code == 404
    assert "p_missing" in response.json()["detail"]
    mock_db.update_conversation_part.assert_not_awaited()


def test_update_conversation_part_feedback_requires_conversation_access():
    app = _build_test_app(_test_user)
    client = TestClient(app)

    get_parts_mock = AsyncMock(return_value=[])
    mock_db = AsyncMock()

    with (
        patch.object(
            conversations,
            "require_conversation_access",
            new=AsyncMock(side_effect=HTTPException(status_code=403, detail="Forbidden")),
        ),
        patch.object(
            conversations.ConversationService,
            "get_conversation_parts",
            new=get_parts_mock,
        ),
        patch.object(conversations, "get_database", new=AsyncMock(return_value=mock_db)),
    ):
        response = client.patch(
            "/conversations/conv_feedback/parts/p_agent/feedback",
            json={"feedback": "thumbs_up"},
        )

    assert response.status_code == 403
    get_parts_mock.assert_not_awaited()
    mock_db.update_conversation_part.assert_not_awaited()


def test_update_conversation_part_feedback_clears_assistant_feedback():
    app = _build_test_app(_test_user)
    client = TestClient(app)

    agent_part = _make_part(part_id="p_agent", part_type="agent_text", seq=1, feedback="thumbs_up")
    updated_part = _make_part(part_id="p_agent", part_type="agent_text", seq=1, feedback=None, feedback_updated_at=None)
    mock_db = AsyncMock()
    mock_db.update_conversation_part = AsyncMock(return_value=updated_part)

    with (
        patch.object(conversations, "require_conversation_access", new=AsyncMock(return_value=None)),
        patch.object(
            conversations.ConversationService,
            "get_conversation_parts",
            new=AsyncMock(return_value=[agent_part]),
        ),
        patch.object(conversations, "get_database", new=AsyncMock(return_value=mock_db)),
    ):
        response = client.patch(
            "/conversations/conv_feedback/parts/p_agent/feedback",
            json={"feedback": None},
        )

    assert response.status_code == 200
    body = response.json()
    assert body["feedback"] is None
    assert body["feedback_updated_at"] is None
    mock_db.update_conversation_part.assert_awaited_once_with(
        "p_agent",
        {
            "feedback": None,
            "feedback_updated_at": None,
        },
    )


def test_update_conversation_part_feedback_requires_feedback_field():
    app = _build_test_app(_test_user)
    client = TestClient(app)

    response = client.patch(
        "/conversations/conv_feedback/parts/p_agent/feedback",
        json={},
    )

    assert response.status_code == 422


def test_update_conversation_part_feedback_rejects_invalid_feedback_value():
    app = _build_test_app(_test_user)
    client = TestClient(app)

    response = client.patch(
        "/conversations/conv_feedback/parts/p_agent/feedback",
        json={"feedback": "bad"},
    )

    assert response.status_code == 422


def test_delete_conversation_returns_404_for_nonexistent():
    app = _build_test_app(_test_user)
    client = TestClient(app)

    with (
        patch.object(
            conversations,
            "require_conversation_access",
            new=AsyncMock(return_value=None),
        ),
        patch.object(
            conversations.ConversationService,
            "delete_conversation",
            new=AsyncMock(return_value=False),
        ),
    ):
        response = client.delete("/conversations/conv_missing")

    assert response.status_code == 404
    assert "not found" in response.json()["detail"]


def test_delete_conversation_succeeds_for_valid_conversation():
    app = _build_test_app(_test_user)
    client = TestClient(app)

    with (
        patch.object(
            conversations,
            "require_conversation_access",
            new=AsyncMock(return_value=None),
        ),
        patch.object(
            conversations.ConversationService,
            "delete_conversation",
            new=AsyncMock(return_value=True),
        ),
    ):
        response = client.delete("/conversations/conv_valid")

    assert response.status_code == 200
    body = response.json()
    assert body["success"] is True
    assert body["conversation_id"] == "conv_valid"


def test_update_conversation_changes_title():
    app = _build_test_app(_test_user)
    client = TestClient(app)

    updated = _make_conversation(conversation_id="conv_upd", title="New Title")

    with (
        patch.object(
            conversations,
            "require_conversation_access",
            new=AsyncMock(return_value=None),
        ),
        patch.object(
            conversations.ConversationService,
            "update_conversation",
            new=AsyncMock(return_value=updated),
        ) as update_mock,
    ):
        response = client.put("/conversations/conv_upd", json={"title": "New Title"})

    assert response.status_code == 200
    body = response.json()
    assert body["success"] is True
    assert body["conversation"]["title"] == "New Title"
    update_mock.assert_awaited_once_with("conv_upd", title="New Title", is_active=None, metadata=None)


def test_get_conversation_llm_format_returns_messages_and_raw_parts():
    app = _build_test_app(_test_user)
    client = TestClient(app)

    user_part = _make_part(part_id="p1", part_type="user", seq=0, content="Hey")
    agent_part = _make_part(part_id="p2", part_type="agent_text", seq=1, content="Hi there")

    llm_history = [
        {"role": "user", "content": "Hey"},
        {"role": "assistant", "content": "Hi there"},
    ]

    with (
        patch.object(
            conversations,
            "require_conversation_access",
            new=AsyncMock(return_value=None),
        ),
        patch.object(
            conversations.ConversationService,
            "get_conversation_parts",
            new=AsyncMock(return_value=[user_part, agent_part]),
        ),
        patch.object(
            conversations.Agent,
            "_rebuild_llm_history_from_parts",
            new=AsyncMock(return_value=llm_history),
        ),
    ):
        response = client.get("/conversations/conv_llm/llm-format")

    assert response.status_code == 200
    body = response.json()
    assert body["conversation_id"] == "conv_llm"
    assert body["message_count"] == 2
    assert len(body["final_state"]["messages"]) == 2
    assert len(body["raw_parts"]) == 2
    assert body["raw_parts"][0]["part_type"] == "user"


def test_timeline_includes_tool_execution_events_in_correct_order():
    """Tool request/response children appear nested under the agent message."""
    app = _build_test_app(_test_user)
    client = TestClient(app)

    conv = _make_conversation(conversation_id="conv_tools")
    user_part = _make_part(part_id="p_user", part_type="user", seq=0, content="Find accounts")
    agent_part = _make_part(
        part_id="p_agent", part_type="agent_text", seq=3, content="Here are the results", call_id="call_agent"
    )
    tool_req = _make_part(
        part_id="p_tool_req",
        part_type="tool_request",
        seq=1,
        call_id="call_tool_1",
        parent_call_id="call_agent",
        root_call_id="call_agent",
        tool_name="search_accounts",
        display_metadata={"label": "Searching accounts", "icon": "search"},
        input_data={"query": "test"},
    )
    tool_resp = _make_part(
        part_id="p_tool_resp",
        part_type="tool_response",
        seq=2,
        call_id="call_tool_1",
        parent_call_id="call_agent",
        root_call_id="call_agent",
        tool_name="search_accounts",
        content='{"results": []}',
    )

    metric = _make_metric(call_id="p_agent")

    mock_db = AsyncMock()
    mock_db.get_conversation_metrics = AsyncMock(return_value=[metric])
    mock_db.get_conversation_attachments = AsyncMock(return_value=[])

    with (
        patch.object(conversations, "require_conversation_access", new=AsyncMock(return_value=None)),
        patch.object(conversations.ConversationService, "get_conversation", new=AsyncMock(return_value=conv)),
        patch.object(conversations, "get_database", new=AsyncMock(return_value=mock_db)),
        patch.object(
            conversations.ConversationService,
            "get_conversation_parts",
            new=AsyncMock(return_value=[user_part, agent_part, tool_req, tool_resp]),
        ),
    ):
        response = client.get("/conversations/conv_tools/timeline")

    assert response.status_code == 200
    body = response.json()
    assert "messages" in body
    # Timeline should have messages; tool events are nested under assistant message
    assert len(body["messages"]) >= 1


def test_unauthorized_access_returns_401():
    """Unauthenticated requests are rejected."""

    def _unauthorized():
        raise HTTPException(status_code=401, detail="Unauthorized")

    app = _build_test_app(_unauthorized)
    client = TestClient(app)

    with patch.object(
        conversations.ConversationService,
        "list_conversations",
        new=AsyncMock(),
    ) as mock_list:
        response = client.get("/conversations")

    assert response.status_code == 401
    mock_list.assert_not_awaited()


def test_conversation_access_denied_returns_404():
    """Access control rejects users who don't own the conversation."""
    app = _build_test_app(_test_user)
    client = TestClient(app)

    with patch.object(
        conversations,
        "require_conversation_access",
        new=AsyncMock(side_effect=HTTPException(status_code=404, detail="Conversation not found")),
    ):
        response = client.get("/conversations/conv_other_user/timeline")

    assert response.status_code == 404


def test_update_conversation_rejects_empty_updates():
    app = _build_test_app(_test_user)
    client = TestClient(app)

    with patch.object(
        conversations,
        "require_conversation_access",
        new=AsyncMock(return_value=None),
    ):
        response = client.put("/conversations/conv_upd", json={})

    # FastAPI parses empty dict as None for the updates parameter since it's dict | None
    # The endpoint checks "if not updates" and returns 400
    assert response.status_code == 400
    assert "No updates provided" in response.json()["detail"]


# ---------------------------------------------------------------------------
# mark-read
# ---------------------------------------------------------------------------


def test_mark_conversation_read_returns_stamped_timestamp():
    app = _build_test_app(_test_user)
    client = TestClient(app)

    stamped = datetime(2026, 4, 26, 12, 0, tzinfo=timezone.utc)
    with patch.object(
        conversations.ConversationService,
        "mark_read",
        new=AsyncMock(return_value=stamped),
    ) as mark_read_mock:
        response = client.post("/conversations/conv_read/mark-read")

    assert response.status_code == 200
    body = response.json()
    assert body == {"id": "conv_read", "last_read_at": stamped.isoformat()}
    mark_read_mock.assert_awaited_once_with("conv_read", "auth0|user_test")


def test_mark_conversation_read_returns_404_when_not_owned_or_missing():
    app = _build_test_app(_test_user)
    client = TestClient(app)

    with patch.object(
        conversations.ConversationService,
        "mark_read",
        new=AsyncMock(return_value=None),
    ):
        response = client.post("/conversations/conv_other_user/mark-read")

    assert response.status_code == 404
    assert "conv_other_user" in response.json()["detail"]


def test_mark_conversation_read_is_idempotent():
    """Two consecutive mark-read calls both succeed and stamp the latest time."""
    app = _build_test_app(_test_user)
    client = TestClient(app)

    first = datetime(2026, 4, 26, 12, 0, tzinfo=timezone.utc)
    second = datetime(2026, 4, 26, 12, 5, tzinfo=timezone.utc)

    with patch.object(
        conversations.ConversationService,
        "mark_read",
        new=AsyncMock(side_effect=[first, second]),
    ):
        first_response = client.post("/conversations/conv_idem/mark-read")
        second_response = client.post("/conversations/conv_idem/mark-read")

    assert first_response.status_code == 200
    assert second_response.status_code == 200
    assert first_response.json()["last_read_at"] == first.isoformat()
    assert second_response.json()["last_read_at"] == second.isoformat()


def test_get_conversation_exposes_last_read_at_and_origin_fields():
    """Regression: the GET response must surface the new origin/read columns
    so the SPA's blue-dot affordance and origin-aware filters can read them.
    """
    app = _build_test_app(_test_user)
    client = TestClient(app)

    last_read_at = datetime(2026, 4, 26, 12, 0, tzinfo=timezone.utc)
    conv = SimpleNamespace(
        id="conv_origin",
        title="Origin",
        agent_id="agent_1",
        user_id="auth0|user_test",
        is_active=True,
        metadata={"source": "playground"},
        created_at=datetime.now(timezone.utc),
        updated_at=datetime.now(timezone.utc),
        source="playground",
        source_id="play_123",
        source_metadata={"recording_url": "https://example.com/r"},
        last_read_at=last_read_at,
    )

    with (
        patch.object(
            conversations,
            "require_conversation_access",
            new=AsyncMock(return_value=None),
        ),
        patch.object(
            conversations.ConversationService,
            "get_conversation",
            new=AsyncMock(return_value=conv),
        ),
    ):
        response = client.get("/conversations/conv_origin")

    assert response.status_code == 200
    body = response.json()
    assert body["source"] == "playground"
    assert body["source_id"] == "play_123"
    assert body["source_metadata"] == {"recording_url": "https://example.com/r"}
    assert body["last_read_at"] == last_read_at.isoformat()
