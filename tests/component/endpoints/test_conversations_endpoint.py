"""
Tests for conversation endpoints.

Covers list, timeline, delete, update, and llm-format endpoints
with mocked ConversationService and database dependencies.
"""

from __future__ import annotations

import asyncio
import base64
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from decimal import Decimal
import hashlib
from inspect import isawaitable
import json
from types import SimpleNamespace
from unittest.mock import ANY, AsyncMock, Mock, patch

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
import pytest

from agentflow_core.agent_lab.conversations import (
    AGENT_LAB_CANDIDATE_ID_KEY,
    AGENT_LAB_CANDIDATES_KEY,
    AGENT_LAB_EXPERIMENT_ID_KEY,
    AGENT_LAB_METADATA_KEY,
)
from agentflow_core.app.api_errors import ApiError, api_error_handler
from agentflow_core.app.conversations import root_turn
from agentflow_core.app.endpoints import (
    conversation_goals,
    conversation_inspection,
    conversation_markers,
    conversation_stream_projection as stream_projection,
    conversation_streams,
    conversation_views,
    conversations,
)
from agentflow_core.budget import tenant_budget_context
from agentflow_core.context_usage import (
    CONTEXT_USAGE_DETAIL_METRIC_KEY,
    CONTEXT_USAGE_SUMMARY_METRIC_KEY,
    DEBUG_CAPTURE_METRIC_KEY,
)
from agentflow_core.conversation_management import conversation_service
from agentflow_core.conversation_visibility import ConversationReadVisibility
from agentflow_core.conversations.conversation_info_service import ConversationInfo
from agentflow_core.database import clock as database_clock
from agentflow_core.database.base import (
    CONVERSATION_STREAMING_TEXT_SIGNATURE_FIELD_SEPARATOR,
    CONVERSATION_STREAMING_TEXT_SIGNATURE_ROW_SEPARATOR,
    ArtifactData,
    ConversationAttentionStatus,
    ConversationData,
    ConversationOriginType,
    ConversationPartData,
    ConversationPartFeedback,
    ConversationPartStatus,
    ConversationPartType,
)
from agentflow_core.database.conversation_pages import ConversationPage, ConversationPageFilters
from agentflow_core.database.conversation_recovery import ConversationRecoverySource
from agentflow_core.database.conversation_timeline_store import ConversationTimelineData
from agentflow_core.database.goal_vocabulary import GoalRunStatus
from agentflow_core.goals import feature_policy
from agentflow_core.goals.budget_context import GOAL_BUDGET_CONTEXT_METADATA_KEY
from agentflow_core.goals.conversation_markers import goal_attention_marker_id
from agentflow_core.goals.errors import GoalServiceError, GoalVersionConflictError
from agentflow_core.goals.metadata import (
    GOAL_METADATA_ACTIVE_ID_KEY,
    GOAL_METADATA_ACTIVE_STATUS_KEY,
    GOAL_METADATA_ACTIVE_VERSION_KEY,
)
from agentflow_core.goals.models import GoalCriterionData, GoalEventData, GoalEvidence, GoalRunData, GoalSnapshot
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.llm.context_snapshot import build_context_usage_snapshot
from agentflow_core.streaming.artifact_draft_projection import ArtifactPrivacyContext
from agentflow_core.utils.datetime_utils import utc_now_naive
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id


def _agent_lab_metadata(**payload):
    return {AGENT_LAB_METADATA_KEY: {AGENT_LAB_CANDIDATES_KEY: payload.pop("candidates", []), **payload}}


@pytest.fixture(autouse=True)
def _goals_enabled_with_fixed_endpoint_clock(monkeypatch):
    monkeypatch.setattr(database_clock, "now_naive", AsyncMock(return_value=datetime(2026, 6, 18, 12)))
    monkeypatch.setattr(
        database_clock, "utc_now", AsyncMock(return_value=datetime(2026, 6, 18, 12, tzinfo=timezone.utc))
    )
    monkeypatch.setattr(feature_policy, "GOAL_FEATURE_TENANT_ALLOWLIST", frozenset({"contoso"}))


@pytest.fixture(autouse=True)
def _mock_read_session_owner(monkeypatch):
    monkeypatch.setattr(conversations, "ConversationTimelineStore", lambda db: db)
    monkeypatch.setattr(conversation_streams, "ConversationStreamStore", lambda owner: owner)
    monkeypatch.setattr(conversation_streams, "AttachmentStore", lambda db: db)

    @asynccontextmanager
    async def session_factory():
        session = AsyncMock()
        session.execute.return_value.mappings = Mock(return_value=[])
        yield session

    for module in (conversations, conversation_streams, conversation_inspection):
        monkeypatch.setattr(
            module, "get_database", AsyncMock(return_value=SimpleNamespace(async_session_factory=session_factory))
        )


@pytest.fixture(autouse=True)
def _mock_artifact_privacy_lookup(monkeypatch):
    # Privacy SQL is covered by the real child-artifact draft integration cases.
    for module in (conversations, conversation_streams, conversation_inspection):
        monkeypatch.setattr(
            module,
            "load_artifact_privacy_context",
            AsyncMock(return_value=ArtifactPrivacyContext(frozenset(), frozenset(), {}, frozenset())),
        )


@pytest.fixture(autouse=True)
def _mock_attention_status_lookup():
    with patch.object(
        conversations.ConversationService,
        "get_attention_status",
        new=AsyncMock(return_value=None),
    ):
        yield


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _build_test_app(current_user_dependency):
    app = FastAPI()
    app.include_router(conversations.router)

    async def bound_principal():
        from agentflow_core.database.connection import set_current_tenant

        principal = current_user_dependency()
        if isawaitable(principal):
            principal = await principal
        set_current_tenant(principal.tenant_name)
        return principal

    app.dependency_overrides[conversations.get_current_principal] = bound_principal
    return app


def _test_user() -> AuthenticatedPrincipal:
    return authenticated_principal_fixture(
        user_id=canonical_test_user_id("auth0|user_test"),
        email="test@example.com",
        tenant_name="tenant-a",
        name="Test User",
        token_scopes=["agentflow:conversations:debug"],
    )


def _test_goal_tenant_user() -> AuthenticatedPrincipal:
    return _test_user().model_copy(
        update={"tenant_name": "contoso", "runtime_budget_context": tenant_budget_context("contoso")}
    )


def _test_plain_user() -> AuthenticatedPrincipal:
    principal = _test_user()
    return principal.model_copy(update={"token_scopes": []})


def _test_machine_without_conversation_scope() -> AuthenticatedPrincipal:
    return authenticated_principal_fixture(
        user_id=canonical_test_user_id("svc|conversation-client", kind="service"),
        email="machine@example.com",
        tenant_name="tenant-a",
        name="Machine Client",
        principal_type="machine",
        auth0_client_id="client_123",
        token_scopes=[],
    )


def _test_machine_with_conversation_scope() -> AuthenticatedPrincipal:
    principal = _test_machine_without_conversation_scope()
    return principal.model_copy(update={"token_scopes": ["agentflow:conversations"]})


def _test_machine_with_all_conversations_scope() -> AuthenticatedPrincipal:
    principal = _test_machine_without_conversation_scope()
    return principal.model_copy(update={"token_scopes": ["agentflow:conversations:all"]})


def _test_machine_with_conversation_debug_scope() -> AuthenticatedPrincipal:
    principal = _test_machine_without_conversation_scope()
    return principal.model_copy(update={"token_scopes": ["agentflow:conversations:debug"]})


def _test_admin_user() -> AuthenticatedPrincipal:
    principal = _test_user()
    return principal.model_copy(update={"token_scopes": ["agentflow:admin"]})


@pytest.mark.parametrize("query", ["offset=0", "offset=", "offset=-1", "cursor=bad", "cursor=", "cursor=" + "a" * 4097])
def test_conversation_cursor_page_rejects_obsolete_or_malformed_inputs(query):
    with (
        patch.object(
            conversations.ConversationService,
            "list_conversation_page",
            AsyncMock(return_value=ConversationPage([], False)),
        ),
        patch.object(conversations.ConversationService, "count_conversations", AsyncMock(return_value=0)),
    ):
        response = TestClient(_build_test_app(_test_user)).get(f"/conversations?{query}")
    assert response.status_code == 400


def _make_conversation(
    *,
    conversation_id: str = "conv_1",
    title: str = "Test Conversation",
    agent_id: str | None = "agent_1",
    owner_user_id: str = canonical_test_user_id("auth0|user_test"),
    is_active: bool = True,
    metadata: dict | None = None,
    origin_type: ConversationOriginType = "user_chat",
    origin_id: str | None = None,
    origin_metadata: dict | None = None,
    last_read_at: datetime | None = None,
    last_message_at: datetime | None = None,
    has_active_generation: bool = False,
    attention_status: ConversationAttentionStatus | None = None,
    active_goal_attention_since: datetime | None = None,
    replay_version: int = 0,
) -> ConversationData:
    now = datetime.now(timezone.utc)
    return ConversationData(
        id=conversation_id,
        title=title,
        agent_id=agent_id,
        owner_user_id=owner_user_id,
        archived_at=None if is_active else now,
        metadata=metadata or {},
        created_at=now,
        updated_at=now,
        origin_type=origin_type,
        origin_id=origin_id,
        origin_metadata=origin_metadata,
        last_read_at=last_read_at,
        last_message_at=last_message_at,
        has_active_generation=has_active_generation,
        attention_status=attention_status,
        active_goal_attention_since=active_goal_attention_since,
        replay_version=replay_version,
    )


def _mock_agent_lookup(agent_id: str = "agent_1"):
    return patch.object(
        conversations,
        "get_active_agent_catalog_entry",
        new=AsyncMock(return_value=SimpleNamespace(id=agent_id)),
    )


def _make_grant(
    *,
    grant_id: str = "grant_1",
    conversation_id: str = "conv_1",
    grantee_type: str = "user",
    grantee_id: str = canonical_test_user_id("auth0|other"),
    access_level: str = "viewer",
    grant_source: str | None = "direct_share",
    granted_by_user_id: str | None = canonical_test_user_id("auth0|user_test"),
) -> SimpleNamespace:
    now = datetime.now(timezone.utc)
    return SimpleNamespace(
        id=grant_id,
        conversation_id=conversation_id,
        grantee_type=grantee_type,
        grantee_id=grantee_id,
        access_level=access_level,
        grant_source=grant_source,
        granted_by_user_id=granted_by_user_id,
        created_at=now,
        updated_at=now,
        revoked_at=None,
    )


def _make_marker(
    *,
    marker_id: str = "cm_review_1",
    conversation_id: str = "conv_1",
    user_id: str | None = None,
    kind: str = "needs_review",
    state: str = "active",
    source_type: str | None = "artifact",
    source_id: str | None = "art_1",
    value: dict | None = None,
    resolved_at: datetime | None = None,
) -> SimpleNamespace:
    now = datetime.now(timezone.utc)
    return SimpleNamespace(
        id=marker_id,
        conversation_id=conversation_id,
        user_id=user_id,
        kind=kind,
        state=state,
        source_type=source_type,
        source_id=source_id,
        value=value or {"artifact_id": source_id or "art_1", "artifact_type": "draft_email"},
        created_at=now,
        updated_at=now,
        resolved_at=resolved_at,
    )


def _make_goal_snapshot(
    *,
    conversation_id: str = "conv_goal",
    status: GoalRunStatus = "waiting",
    archived_at: datetime | None = None,
) -> GoalSnapshot:
    now = datetime(2026, 6, 18, 12, 0, tzinfo=timezone.utc)
    evidence = GoalEvidence(
        source_type="tool_result",
        source_id="tool_1",
        summary="Found the account owner's calendar availability.",
    )
    return GoalSnapshot(
        goal=GoalRunData(
            id="goal_1",
            conversation_id=conversation_id,
            objective="Book a meeting with Contact A at Account 1",
            status=status,
            version=3,
            created_by_user_id=canonical_test_user_id("auth0|user_test"),
            current_summary="Drafted the invite and need a confirmation before sending.",
            current_status_message="Approve the calendar invite before I send it.",
            extra_metadata={"source": "chat"},
            created_at=now,
            updated_at=now,
            completed_at=now if status == "completed" else None,
            cancelled_at=now if status == "cancelled" else None,
            archived_at=archived_at,
        ),
        criteria=[
            GoalCriterionData(
                id="gcrit_1",
                goal_id="goal_1",
                title="Find an attendee-compatible time",
                status="satisfied",
                ordinal=0,
                note="Tuesday 2 PM works for the required attendees.",
                evidence=[evidence],
                extra_metadata={},
                created_at=now,
                updated_at=now,
            )
        ],
    )


def _make_goal_event(*, conversation_id: str = "conv_goal") -> GoalEventData:
    return GoalEventData(
        id="gevt_1",
        goal_id="goal_1",
        conversation_id=conversation_id,
        sequence=2,
        event_type="checkpointed",
        actor_type="agent",
        actor_id="MainAgent",
        from_status="in_progress",
        to_status="waiting",
        from_version=2,
        to_version=3,
        payload={"outcome": "ask_user"},
        evidence=[
            GoalEvidence(
                source_type="tool_result",
                source_id="calendar_lookup_1",
                summary="Calendar lookup found Tuesday 2 PM as available.",
            )
        ],
        created_at=datetime(2026, 6, 18, 12, 5, tzinfo=timezone.utc),
    )


def _make_part(
    *,
    part_id: str,
    conversation_id: str = "conv_1",
    part_type: ConversationPartType = "user",
    seq: int = 0,
    content: str = "hello",
    call_id: str | None = None,
    parent_call_id: str | None = None,
    root_call_id: str | None = None,
    tool_name: str | None = None,
    status: ConversationPartStatus = "completed",
    input_data: dict | None = None,
    output_data: dict | None = None,
    error_info: dict | None = None,
    display_metadata: dict | None = None,
    enrichment_data: dict | None = None,
    extra_metadata: dict | None = None,
    feedback: ConversationPartFeedback | None = None,
    feedback_updated_at: datetime | None = None,
    replaced_at: datetime | None = None,
) -> ConversationPartData:
    now = datetime.now(timezone.utc)
    return ConversationPartData(
        id=part_id,
        conversation_id=conversation_id,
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
        output_data=output_data,
        error_info=error_info,
        duration_ms=100,
        started_at=now,
        completed_at=now,
        replaced_at=replaced_at,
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


def test_pending_execution_signature_uses_stable_json_order_and_hash():
    part_with_seq = _make_part(part_id="tool_b", part_type="tool_request", seq=2, status="running")
    part_with_seq.output_data = {"b": 2, "a": 1}
    part_without_seq = SimpleNamespace(id="tool_a", seq=None, status="queued", output_data=None)

    separator = CONVERSATION_STREAMING_TEXT_SIGNATURE_FIELD_SEPARATOR
    row_separator = CONVERSATION_STREAMING_TEXT_SIGNATURE_ROW_SEPARATOR
    expected_payload = row_separator.join(
        [
            separator.join(["tool_b", "2", "running", '{"a":1,"b":2}']),
            separator.join(["tool_a", "", "queued", ""]),
        ]
    )

    assert (
        conversation_streams.pending_execution_signature([part_without_seq, part_with_seq])
        == hashlib.md5(
            expected_payload.encode("utf-8"),
            usedforsecurity=False,
        ).hexdigest()
    )


def test_streaming_text_signature_detects_same_length_content_replacements():
    initial_part = _make_part(
        part_id="p_agent",
        conversation_id="conv_stream_signature",
        part_type="agent_text",
        seq=1,
        content="Hello",
        status="streaming",
        extra_metadata={"stream_state": "streaming", "partial": True},
    )
    replaced_part = _make_part(
        part_id="p_agent",
        conversation_id="conv_stream_signature",
        part_type="agent_text",
        seq=1,
        content="Jello",
        status="streaming",
        extra_metadata={"stream_state": "streaming", "partial": True},
    )

    assert stream_projection.streaming_text_signature([initial_part]) != stream_projection.streaming_text_signature(
        [replaced_part]
    )


@pytest.mark.parametrize(
    "attention_since", [datetime(2026, 7, 1, 12, 0), datetime(2026, 7, 1, 12, 0, tzinfo=timezone.utc)]
)
def test_conversation_summary_payload_exposes_open_goal_summary(attention_since):
    conversation = _make_conversation(
        metadata={
            GOAL_METADATA_ACTIVE_ID_KEY: "goal_1",
            GOAL_METADATA_ACTIVE_STATUS_KEY: "waiting",
            GOAL_METADATA_ACTIVE_VERSION_KEY: 3,
        },
        active_goal_attention_since=attention_since,
    )

    payload = conversation_views._conversation_summary_payload(conversation)

    assert payload["has_active_goal"] is True
    assert payload["active_goal_id"] == "goal_1"
    assert payload["active_goal_status"] == "waiting"
    assert payload["active_goal_version"] == 3
    assert payload["active_goal_attention_since"] == "2026-07-01T12:00:00+00:00"
    marker = _make_marker(source_type="goal", source_id="goal_1")
    marker.created_at = attention_since
    assert (
        conversation_views._conversation_marker_to_response(marker).created_at == payload["active_goal_attention_since"]
    )


def test_conversation_summary_payload_treats_paused_goal_as_open():
    conversation = _make_conversation(
        metadata={
            GOAL_METADATA_ACTIVE_ID_KEY: "goal_1",
            GOAL_METADATA_ACTIVE_STATUS_KEY: "paused",
            GOAL_METADATA_ACTIVE_VERSION_KEY: 3,
        }
    )

    payload = conversation_views._conversation_summary_payload(conversation)

    assert payload["has_active_goal"] is True
    assert payload["active_goal_id"] == "goal_1"
    assert payload["active_goal_status"] == "paused"
    assert payload["active_goal_version"] == 3


def _make_run(
    *,
    run_id: str = "run_1",
    conversation_id: str = "conv_1",
    status: str = "running",
    message_id: str | None = None,
    root_call_id: str | None = "call_1",
) -> SimpleNamespace:
    now = datetime.now(timezone.utc)
    return SimpleNamespace(
        id=run_id,
        conversation_id=conversation_id,
        message_id=message_id,
        root_call_id=root_call_id,
        user_id=canonical_test_user_id("auth0|user_test"),
        status=status,
        started_at=now,
        updated_at=now,
        completed_at=now if status in {"completed", "failed", "cancelled"} else None,
        error_info=None,
        metadata={},
    )


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


def test_list_all_conversations_returns_cursor_summary_without_count():
    convs = [
        _make_conversation(
            conversation_id="conv_2",
            has_active_generation=True,
            attention_status="needs_approval",
        ),
        _make_conversation(conversation_id="conv_1", title=None),
    ]
    convs[0].latest_run_status = "failed"
    page = AsyncMock(return_value=ConversationPage(convs, True))
    count = AsyncMock(side_effect=AssertionError("Page loading must not count"))
    with (
        patch.object(conversations.ConversationService, "list_conversation_page", page),
        patch.object(conversations.ConversationService, "count_conversations", count),
    ):
        response = TestClient(_build_test_app(_test_user)).get(
            "/conversations", params={"limit": 2, "attention_status": "needs_review"}
        )
    assert response.status_code == 200
    body = response.json()
    assert set(body) == {"conversations", "next_cursor", "has_more"}
    assert body["has_more"] is True and isinstance(body["next_cursor"], str)
    assert [item["id"] for item in body["conversations"]] == ["conv_2", "conv_1"]
    assert body["conversations"][1]["title"] == "New Conversation"
    assert body["conversations"][0]["latest_run_status"] == "failed"
    assert body["conversations"][1]["latest_run_status"] is None
    assert body["conversations"][0]["has_active_generation"] is True
    assert body["conversations"][1]["has_active_generation"] is False
    assert body["conversations"][0]["attention_status"] == "needs_approval"
    assert body["conversations"][1]["attention_status"] is None
    assert page.await_args.kwargs["filters"] == ConversationPageFilters(
        user_id=_test_user().user_id,
        exclude_origin_type="experiment",
        attention_user_id=_test_user().user_id,
        viewer_user_id=_test_user().user_id,
        attention_status="needs_review",
    )
    assert page.await_args.kwargs["limit"] == 2
    assert page.await_args.kwargs["after"] is None
    assert page.await_args.kwargs["visibility"] is None
    count.assert_not_awaited()


@pytest.mark.parametrize("rows,has_more", [(2, True), (2, False), (1, False), (0, False)])
def test_conversation_cursor_page_boundaries_and_continuation(rows, has_more):
    # Valid Unicode IDs must survive the cursor round trip unchanged.
    page = [_make_conversation(conversation_id=f"conv_é🐍_{index}") for index in range(rows)]
    read = AsyncMock(return_value=ConversationPage(page, has_more))
    with patch.object(conversations.ConversationService, "list_conversation_page", read):
        client = TestClient(_build_test_app(_test_user))
        response = client.get("/conversations", params={"limit": 2})
        assert response.status_code == 200
        body = response.json()
        assert len(body["conversations"]) == rows
        assert body["has_more"] is has_more
        if has_more:
            read.return_value = ConversationPage([], False)
            continuation = client.get("/conversations", params={"limit": 2, "cursor": body["next_cursor"]})
            assert continuation.status_code == 200
            assert read.await_args.kwargs["after"].id == page[-1].id
        else:
            assert body["next_cursor"] is None


def test_conversation_list_openapi_requires_cursor_page_fields():
    schema = _build_test_app(_test_user).openapi()["components"]["schemas"]["ConversationListResponse"]
    assert set(schema["required"]) == {"conversations", "next_cursor", "has_more"}
    assert set(schema["properties"]) == {"conversations", "next_cursor", "has_more"}
    assert schema["properties"]["has_more"] == {"type": "boolean", "title": "Has More"}


@pytest.mark.parametrize(
    "params,expected_status,limit",
    [({}, 200, 50), ({"limit": 100}, 200, 100), ({"limit": 101}, 422, None), ({"limit": 0}, 422, None)],
)
def test_conversation_cursor_page_enforces_default_and_maximum_limit(params, expected_status, limit):
    read = AsyncMock(return_value=ConversationPage([], False))
    with patch.object(conversations.ConversationService, "list_conversation_page", read):
        response = TestClient(_build_test_app(_test_user)).get("/conversations", params=params)
    assert response.status_code == expected_status
    if limit is None:
        read.assert_not_awaited()
    else:
        assert read.await_args.kwargs["limit"] == limit


def test_cursor_page_maps_tenant_visibility_mismatch_to_forbidden(monkeypatch):
    monkeypatch.setattr(
        conversations,
        "resolve_conversation_read_visibility",
        AsyncMock(return_value=ConversationReadVisibility("tenant-a", ("account-a",))),
    )
    monkeypatch.setattr(conversation_service, "get_current_tenant", lambda: "tenant-b")
    client = TestClient(_build_test_app(_test_admin_user), raise_server_exceptions=False)
    response = client.get("/conversations?scope=tenant")
    assert response.status_code == 403
    assert response.json() == {"detail": "Conversation scope does not match the authenticated tenant."}


@pytest.mark.parametrize("change", ["tenant", "caller", "scope", "filter", "target", "membership", "permission"])
def test_conversation_cursor_rejects_changed_access_or_query_context(change, monkeypatch):
    principal = [_test_admin_user()]
    visibility = [ConversationReadVisibility("tenant-a", ("account-a",))]
    resolver = AsyncMock(side_effect=lambda *_: visibility[0])
    monkeypatch.setattr(conversations, "resolve_conversation_read_visibility", resolver)
    read = AsyncMock(return_value=ConversationPage([_make_conversation()], True))
    with patch.object(conversations.ConversationService, "list_conversation_page", read):
        client = TestClient(_build_test_app(lambda: principal[0]))
        first = client.get("/conversations?scope=tenant")
        assert first.status_code == 200
        params = {"scope": "tenant", "cursor": first.json()["next_cursor"]}
        headers = {}
        if change == "tenant":
            principal[0] = principal[0].model_copy(update={"tenant_name": "tenant-b"})
        elif change == "caller":
            principal[0] = _test_machine_with_all_conversations_scope()
        elif change == "scope":
            params["scope"] = "visible"
        elif change == "filter":
            params["feedback"] = "positive"
        elif change == "target":
            headers["x-agentflow-scope-id"] = "other-target"
        elif change == "membership":
            visibility[0] = ConversationReadVisibility("tenant-a", ("account-a", "account-b"))
        else:
            principal[0] = principal[0].model_copy(update={"token_scopes": []})
        response = client.get("/conversations", params=params, headers=headers)
    assert response.status_code == (403 if change == "permission" else 400)
    assert read.await_count == 1
    assert resolver.await_count == (1 if change in {"permission", "scope"} else 2)


@pytest.mark.parametrize(
    "field,value",
    [
        ("v", 2),
        ("v", True),
        ("order", "id:asc"),
        ("id", ""),
        ("id", 42),
        ("id", "nul\x00id"),
        ("id", "\ud800"),
        ("id", "\udfff"),
        ("updated_at", "2026-01-01T00:00:00"),
        ("updated_at", "invalid"),
        ("extra", "unknown"),
    ],
)
def test_conversation_cursor_rejects_invalid_payload(field, value):
    read = AsyncMock(return_value=ConversationPage([_make_conversation()], True))
    with patch.object(conversations.ConversationService, "list_conversation_page", read):
        client = TestClient(_build_test_app(_test_user))
        first = client.get("/conversations")
        assert first.status_code == 200
        cursor = first.json()["next_cursor"]
        payload = json.loads(base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)))
        payload[field] = value
        cursor = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")
        response = client.get("/conversations", params={"cursor": cursor})
    assert response.status_code == 400
    assert response.json() == {"detail": "Invalid or mismatched conversation cursor."}
    assert read.await_count == 1


def test_count_conversation_inbox_route_returns_aggregate_counts():
    app = _build_test_app(_test_user)
    client = TestClient(app)

    count_conversation_inbox = AsyncMock(
        return_value={
            "all": 9,
            "read": 6,
            "unread": 3,
            "needs_approval": 1,
            "needs_reply": 1,
            "needs_review": 1,
        }
    )
    with patch.object(
        conversations.ConversationService,
        "count_conversation_inbox",
        new=count_conversation_inbox,
    ):
        response = client.get(
            "/conversations/counts",
            params={
                "origin_type": "user_chat,workflow_chat",
                "exclude_origin_type": "workflow_chat",
                "access_level": "viewer",
            },
        )

    assert response.status_code == 200
    assert response.json() == {
        "all": 9,
        "read": 6,
        "unread": 3,
        "needs_approval": 1,
        "needs_reply": 1,
        "needs_review": 1,
    }
    count_conversation_inbox.assert_awaited_once_with(
        user_id=canonical_test_user_id("auth0|user_test"),
        agent_id=None,
        origin_type="user_chat,workflow_chat",
        context_ref_filter=None,
        exclude_origin_type="workflow_chat",
        attention_user_id=canonical_test_user_id("auth0|user_test"),
        access_level="viewer",
        unread=None,
        viewer_user_id=canonical_test_user_id("auth0|user_test"),
        session=ANY,
    )


def test_count_tenant_scope_conversations_requires_admin_or_all_scope():
    app = _build_test_app(_test_plain_user)
    client = TestClient(app)

    with patch.object(conversations.ConversationService, "count_conversation_inbox", new=AsyncMock()) as mock_count:
        response = client.get(
            "/conversations/counts",
            params={"scope": "tenant", "origin_type": "workflow_chat"},
        )

    assert response.status_code == 403
    assert "agentflow:conversations:all" in response.json()["detail"]
    mock_count.assert_not_awaited()


def test_count_tenant_scope_conversations_all_scope_removes_user_filter():
    app = _build_test_app(_test_machine_with_all_conversations_scope)
    client = TestClient(app)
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

    with patch.object(
        conversations.ConversationService,
        "count_conversation_inbox",
        new=count_conversation_inbox,
    ):
        response = client.get(
            "/conversations/counts",
            params={"scope": "tenant", "origin_type": "workflow_chat"},
        )

    assert response.status_code == 200
    assert count_conversation_inbox.await_args.kwargs["user_id"] is None


def test_list_tenant_scope_conversations_requires_admin_or_all_scope():
    app = _build_test_app(_test_plain_user)
    client = TestClient(app)

    with patch.object(conversations.ConversationService, "list_conversation_page", new=AsyncMock()) as mock_list:
        response = client.get(
            "/conversations",
            params={"scope": "tenant", "origin_type": "workflow_chat"},
        )

    assert response.status_code == 403
    assert "agentflow:conversations:all" in response.json()["detail"]
    mock_list.assert_not_awaited()


def test_selected_account_read_carries_verified_visibility_to_page_and_total(monkeypatch):
    from agentflow_core.app.endpoints import conversation_read_scope, scope_selection
    from agentflow_core.plugins.contracts import ScopeOption, ScopePath, ScopeRef

    root = ScopeRef(provider="test-scope", scope_type="product", scope_id="product-a")
    account = ScopeRef(provider="test-scope", scope_type="account", scope_id="account-a")
    path = ScopePath(
        segments=(
            ScopeOption(ref=root, display_name="Product"),
            ScopeOption(ref=account, parent_ref=root, display_name="Account"),
        )
    )
    resolver = SimpleNamespace(resolve_scope_path=AsyncMock(return_value=path))
    monkeypatch.setattr(conversation_read_scope, "get_current_tenant", lambda: "tenant-a")
    monkeypatch.setattr(scope_selection.config_settings, "AGENTFLOW_SCOPE_RESOLVER_PROVIDER", "test-scope")
    monkeypatch.setattr(scope_selection.config_settings, "AGENTFLOW_TENANT_MAPPING_PROVIDER", "default")
    monkeypatch.setattr(scope_selection.plugin_registry, "get_scope_resolver", lambda _: resolver)
    app = _build_test_app(_test_admin_user)
    page = AsyncMock(return_value=ConversationPage([], False))
    total = AsyncMock(return_value=0)
    with (
        patch.object(conversations.ConversationService, "list_conversation_page", page),
        patch.object(conversations.ConversationService, "count_conversations", total),
    ):
        response = TestClient(app).get(
            "/conversations?scope=tenant",
            headers={
                "x-agentflow-scope-provider": "test-scope",
                "x-agentflow-scope-type": "account",
                "x-agentflow-scope-id": "account-a",
            },
        )
    assert response.status_code == 200
    visibility = page.await_args.kwargs["visibility"]
    assert visibility.tenant_name == "tenant-a"
    assert len(visibility.scope_partition_keys) == 1
    total.assert_not_awaited()
    resolver.resolve_scope_path.assert_awaited_once()


def test_list_tenant_scope_conversations_all_scope_removes_user_filter():
    app = _build_test_app(_test_machine_with_all_conversations_scope)
    client = TestClient(app)

    with (
        patch.object(
            conversations.ConversationService,
            "list_conversation_page",
            new=AsyncMock(return_value=ConversationPage([], False)),
        ) as mock_list,
        patch.object(
            conversations.ConversationService,
            "count_conversations",
            new=AsyncMock(return_value=0),
        ),
    ):
        response = client.get(
            "/conversations",
            params={"scope": "tenant", "origin_type": "workflow_chat"},
        )

    assert response.status_code == 200
    assert mock_list.await_args.kwargs["filters"].user_id is None


def test_list_tenant_scope_conversations_applies_all_filters_to_page_and_total():
    app = _build_test_app(_test_machine_with_all_conversations_scope)
    client = TestClient(app)

    with (
        patch.object(
            conversations.ConversationService,
            "list_conversation_page",
            new=AsyncMock(return_value=ConversationPage([_make_conversation()], True)),
        ) as mock_list,
        patch.object(
            conversations.ConversationService,
            "count_conversations",
            new=AsyncMock(return_value=2),
        ) as mock_count,
        patch.object(
            conversations,
            "get_active_agent_catalog_entry",
            new=AsyncMock(return_value=SimpleNamespace(id="agent_1")),
        ) as mock_get_agent,
    ):
        response = client.get(
            "/conversations",
            params={
                "limit": 1,
                "scope": "tenant",
                "agent_id": "agent_1",
                "origin_type": "workflow_chat,user_chat",
                "exclude_origin_type": "system_chat",
                "context_ref_system": "contoso",
                "context_ref_type": "journey",
                "context_ref_id": "journey-123",
                "context_ref_relationship": "workflow",
                "attention_status": "needs_review",
                "access_level": "viewer",
                "unread": True,
            },
        )

    assert response.status_code == 200
    assert response.json()["has_more"] is True
    expected_filter = {
        "ref_system": "contoso",
        "ref_type": "journey",
        "ref_id": "journey-123",
        "relationship": "workflow",
    }
    expected_filters = {
        "session": ANY,
        "user_id": None,
        "owner_user_id": None,
        "agent_id": "agent_1",
        "feedback": None,
        "origin_type": "workflow_chat,user_chat",
        "context_ref_filter": expected_filter,
        "exclude_origin_type": "system_chat",
        "attention_status": "needs_review",
        "attention_user_id": _test_machine_with_all_conversations_scope().user_id,
        "access_level": "viewer",
        "unread": True,
        "viewer_user_id": _test_machine_with_all_conversations_scope().user_id,
    }
    expected_filters.pop("session")
    assert mock_list.await_args.kwargs["filters"] == ConversationPageFilters(**expected_filters)
    assert mock_list.await_args.kwargs["limit"] == 1
    mock_count.assert_not_awaited()
    mock_get_agent.assert_awaited_once_with("agent_1", session=ANY)


def test_list_tenant_scope_conversations_supports_admin_review_filters_and_summary():
    app = _build_test_app(_test_machine_with_all_conversations_scope)
    client = TestClient(app)
    owner_user_id = canonical_test_user_id("auth0|owner")
    conversation = _make_conversation(owner_user_id=owner_user_id, agent_id="agent_review")
    conversation.has_positive_feedback = True
    conversation.has_negative_feedback = True

    with (
        patch.object(
            conversations.ConversationService,
            "list_conversation_page",
            new=AsyncMock(return_value=ConversationPage([conversation], False)),
        ) as mock_list,
        patch.object(
            conversations.ConversationService,
            "count_conversations",
            new=AsyncMock(return_value=1),
        ),
        patch.object(
            conversations,
            "get_active_agent_catalog_entry",
            new=AsyncMock(return_value=SimpleNamespace(id="agent_review")),
        ),
    ):
        response = client.get(
            "/conversations",
            params={
                "scope": "tenant",
                "owner_user_id": owner_user_id,
                "agent_id": "agent_review",
                "feedback": "negative",
            },
        )

    assert response.status_code == 200
    body = response.json()
    assert body["conversations"][0]["owner_user_id"] == owner_user_id
    assert body["conversations"][0]["feedback_summary"] == {"positive": True, "negative": True}
    assert mock_list.await_args.kwargs["filters"].owner_user_id == owner_user_id
    assert mock_list.await_args.kwargs["filters"].feedback == "negative"


def test_list_tenant_scope_conversations_supports_multiple_owner_filters():
    app = _build_test_app(_test_machine_with_all_conversations_scope)
    client = TestClient(app)
    owner_user_ids = [
        canonical_test_user_id("auth0|owner_1"),
        canonical_test_user_id("auth0|owner_2"),
    ]

    with (
        patch.object(
            conversations.ConversationService,
            "list_conversation_page",
            new=AsyncMock(return_value=ConversationPage([], False)),
        ) as mock_list,
        patch.object(
            conversations.ConversationService,
            "count_conversations",
            new=AsyncMock(return_value=0),
        ),
    ):
        response = client.get(
            "/conversations",
            params={
                "scope": "tenant",
                "owner_user_ids": ",".join(owner_user_ids),
                "topic_id": "other",
            },
        )

    assert mock_list.await_args.kwargs["filters"].topic_id == "other"
    assert response.status_code == 200
    assert mock_list.await_args.kwargs["filters"].owner_user_ids == tuple(owner_user_ids)


def test_list_conversations_rejects_partial_context_ref_filter():
    app = _build_test_app(_test_machine_with_all_conversations_scope)
    client = TestClient(app)

    with patch.object(conversations.ConversationService, "list_conversation_page", new=AsyncMock()) as mock_list:
        response = client.get(
            "/conversations",
            params={"scope": "tenant", "context_ref_system": "contoso"},
        )

    assert response.status_code == 400
    assert "context_ref_system, context_ref_type, and context_ref_id" in response.json()["detail"]
    mock_list.assert_not_awaited()


def test_list_conversations_rejects_context_ref_filter_whitespace_repair():
    app = _build_test_app(_test_machine_with_all_conversations_scope)
    client = TestClient(app)

    with patch.object(conversations.ConversationService, "list_conversation_page", new=AsyncMock()) as mock_list:
        response = client.get(
            "/conversations",
            params={
                "scope": "tenant",
                "context_ref_system": " contoso ",
                "context_ref_type": "journey",
                "context_ref_id": "journey-123",
            },
        )

    assert response.status_code == 400
    assert "context_ref_system cannot include leading or trailing whitespace" in response.json()["detail"]
    mock_list.assert_not_awaited()


def test_list_current_user_conversations_requires_base_scope_for_machine_tokens():
    app = _build_test_app(_test_machine_with_all_conversations_scope)
    client = TestClient(app)

    with patch.object(conversations.ConversationService, "list_conversation_page", new=AsyncMock()) as mock_list:
        response = client.get("/conversations")

    assert response.status_code == 403
    assert "agentflow:conversations" in response.json()["detail"]
    mock_list.assert_not_awaited()


def test_search_conversations_rejects_blank_query():
    app = _build_test_app(_test_user)
    client = TestClient(app)

    with patch.object(conversations.ConversationService, "search_conversations", new=AsyncMock()) as mock_search:
        response = client.get("/conversations/search", params={"q": "   "})

    assert response.status_code == 400
    assert "blank" in response.json()["detail"]
    mock_search.assert_not_awaited()


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"x-agentflow-scope-provider": "directory", "x-agentflow-scope-type": "division", "x-agentflow-scope-id": "d"},
    ],
)
def test_member_search_trims_query_and_ignores_selection(headers, monkeypatch):
    from agentflow_core.config.settings import settings

    monkeypatch.setattr(settings, "RUNTIME_SCOPE_PARTITIONING_ENABLED", False)
    app = _build_test_app(_test_plain_user)
    client = TestClient(app)
    conv = _make_conversation(conversation_id="conv_search", title="Search hit")

    with patch.object(
        conversations.ConversationService,
        "search_conversations",
        new=AsyncMock(return_value=[conv]),
    ) as mock_search:
        response = client.get("/conversations/search", params={"q": "  renewal  ", "limit": 5}, headers=headers)

    assert response.status_code == 200
    body = response.json()
    assert body["query"] == "renewal"
    assert body["total"] == 1
    mock_search.assert_awaited_once_with(
        "renewal",
        limit=5,
        user_id=canonical_test_user_id("auth0|user_test"),
        exclude_origin_type="experiment",
        attention_user_id=canonical_test_user_id("auth0|user_test"),
    )


def test_create_conversation_returns_persisted_shell():
    app = _build_test_app(_test_user)
    client = TestClient(app)
    conv = _make_conversation(conversation_id="conv_created", agent_id="agent_1", origin_type="user_chat")

    # No origin_id -> the endpoint takes the plain create path.
    with (
        _mock_agent_lookup("agent_1"),
        patch.object(
            conversations.ConversationService,
            "create_conversation",
            new=AsyncMock(return_value=conv),
        ) as create_mock,
    ):
        response = client.post(
            "/conversations",
            json={"agent_id": "agent_1", "origin_type": "user_chat"},
        )

    assert response.status_code == 200
    body = response.json()
    assert body["created"] is True
    assert body["conversation"]["id"] == "conv_created"
    assert body["conversation"]["origin_type"] == "user_chat"
    create_mock.assert_awaited_once()
    assert create_mock.await_args.kwargs["owner_user_id"] == canonical_test_user_id("auth0|user_test")
    assert create_mock.await_args.kwargs["agent_id"] == "agent_1"


def test_create_conversation_accepts_sub_agent_id():
    """Any existing active agent id — including a user-created sub-agent chosen as
    the chat root — is accepted and pinned to the conversation; creation validates
    existence via the active agent catalog rather than restricting to main agents."""
    app = _build_test_app(_test_user)
    client = TestClient(app)
    conv = _make_conversation(conversation_id="conv_sub", agent_id="sub_agent_db_id", origin_type="user_chat")

    with (
        _mock_agent_lookup("sub_agent_db_id"),
        patch.object(
            conversations.ConversationService,
            "create_conversation",
            new=AsyncMock(return_value=conv),
        ) as create_mock,
    ):
        response = client.post(
            "/conversations",
            json={"agent_id": "sub_agent_db_id", "origin_type": "user_chat"},
        )

    assert response.status_code == 200
    body = response.json()
    assert body["created"] is True
    assert body["conversation"]["agent_id"] == "sub_agent_db_id"
    create_mock.assert_awaited_once()
    assert create_mock.await_args.kwargs["agent_id"] == "sub_agent_db_id"


def test_create_conversation_defaults_to_main_agent_database_id():
    app = _build_test_app(_test_user)
    client = TestClient(app)
    conv = _make_conversation(conversation_id="conv_created", agent_id="agent_main_db", origin_type="user_chat")

    with (
        patch.object(
            conversations,
            "require_main_agent",
            new=AsyncMock(return_value=SimpleNamespace(_db_agent_id="agent_main_db")),
        ),
        patch.object(
            conversations.ConversationService,
            "create_conversation",
            new=AsyncMock(return_value=conv),
        ) as create_mock,
    ):
        response = client.post(
            "/conversations",
            json={"origin_type": "user_chat"},
        )

    assert response.status_code == 200
    body = response.json()
    assert body["created"] is True
    assert body["conversation"]["agent_id"] == "agent_main_db"
    create_mock.assert_awaited_once()
    assert create_mock.await_args.kwargs["agent_id"] == "agent_main_db"


def test_create_conversation_rejects_unbound_default_agent():
    app = _build_test_app(_test_user)
    client = TestClient(app)

    with patch.object(
        conversations, "require_main_agent", new=AsyncMock(return_value=SimpleNamespace(_db_agent_id=None))
    ):
        response = client.post(
            "/conversations",
            json={"origin_type": "user_chat"},
        )

    assert response.status_code == 503
    assert "database id" in response.json()["detail"]


def test_create_conversation_rejects_agent_id_requiring_whitespace_repair():
    app = _build_test_app(_test_user)
    client = TestClient(app)

    response = client.post(
        "/conversations",
        json={"agent_id": " agent_1 ", "source": "sdk"},
    )

    assert response.status_code == 422


def test_create_conversation_rejects_agent_lab_origin_type():
    app = _build_test_app(_test_user)
    client = TestClient(app)

    response = client.post("/conversations", json={"origin_type": "agent_lab"})

    assert response.status_code == 422
    assert "reserved for Agent Lab endpoints" in str(response.json()["detail"])


def test_create_conversation_rejects_agent_lab_metadata_keys():
    app = _build_test_app(_test_user)
    client = TestClient(app)

    response = client.post(
        "/conversations",
        json={
            "origin_type": "user_chat",
            "metadata": {AGENT_LAB_METADATA_KEY: {"session_id": "conv_lab"}},
        },
    )

    assert response.status_code == 422
    assert "Agent Lab metadata keys are reserved" in str(response.json()["detail"])


def test_create_conversation_rejects_agent_lab_origin_metadata_keys():
    app = _build_test_app(_test_user)
    client = TestClient(app)

    response = client.post(
        "/conversations",
        json={
            "origin_type": "user_chat",
            "origin_metadata": {AGENT_LAB_METADATA_KEY: {"session_id": "conv_lab", "candidates": []}},
        },
    )

    assert response.status_code == 422
    assert "Agent Lab metadata keys are reserved" in str(response.json()["detail"])


def test_conversation_routes_reject_unscoped_machine_principal():
    app = _build_test_app(_test_machine_without_conversation_scope)
    client = TestClient(app)

    response = client.get("/conversations")

    assert response.status_code == 403
    assert "agentflow:conversations" in response.json()["detail"]


def test_conversation_routes_allow_scoped_machine_principal():
    app = _build_test_app(_test_machine_with_conversation_scope)
    client = TestClient(app)

    with (
        patch.object(
            conversations.ConversationService,
            "list_conversation_page",
            new=AsyncMock(return_value=ConversationPage([], False)),
        ),
        patch.object(
            conversations.ConversationService,
            "count_conversations",
            new=AsyncMock(return_value=0),
        ),
    ):
        response = client.get("/conversations")

    assert response.status_code == 200


def test_list_conversation_grants_requires_owner_access_and_returns_active_grants():
    app = _build_test_app(_test_user)
    client = TestClient(app)
    direct_grant = _make_grant(grant_id="grant_direct", access_level="editor")

    with (
        patch.object(conversations, "require_conversation_access", new=AsyncMock(return_value=None)) as access_mock,
        patch.object(
            conversations.ConversationService,
            "list_grants",
            new=AsyncMock(return_value=[direct_grant]),
        ),
    ):
        response = client.get("/conversations/conv_1/grants")

    assert response.status_code == 200
    body = response.json()
    assert body["grants"][0]["id"] == "grant_direct"
    assert body["grants"][0]["access_level"] == "editor"
    access_mock.assert_awaited_once_with(
        "conv_1", canonical_test_user_id("auth0|user_test"), required_access_level="owner"
    )


def test_upsert_conversation_grant_requires_exact_direct_share_values():
    app = _build_test_app(_test_user)
    client = TestClient(app)
    direct_grant = _make_grant(grant_id="grant_direct", access_level="editor")

    with (
        patch.object(conversations, "require_conversation_access", new=AsyncMock(return_value=None)),
        patch.object(
            conversations.ConversationService,
            "upsert_grant",
            new=AsyncMock(return_value=direct_grant),
        ) as upsert_mock,
    ):
        response = client.put(
            "/conversations/conv_1/grants",
            json={
                "grantee_type": "user",
                "grantee_id": canonical_test_user_id("auth0|other"),
                "access_level": "editor",
            },
        )

    assert response.status_code == 200
    assert response.json()["grant_source"] == "direct_share"
    upsert_mock.assert_awaited_once_with(
        conversation_id="conv_1",
        grantee_type="user",
        grantee_id=canonical_test_user_id("auth0|other"),
        access_level="editor",
        grant_source="direct_share",
        granted_by_user_id=canonical_test_user_id("auth0|user_test"),
    )


def test_upsert_conversation_grant_rejects_whitespace_padded_grantee_id():
    app = _build_test_app(_test_user)
    client = TestClient(app)

    with patch.object(conversations, "require_conversation_access", new=AsyncMock(return_value=None)):
        response = client.put(
            "/conversations/conv_1/grants",
            json={"grantee_type": "user", "grantee_id": " auth0|other ", "access_level": "editor"},
        )

    assert response.status_code == 400
    assert "grantee_id cannot include leading or trailing whitespace" in response.json()["detail"]


def test_upsert_conversation_grant_rejects_tenant_write_grants():
    app = _build_test_app(_test_user)
    client = TestClient(app)

    with (
        patch.object(conversations, "require_conversation_access", new=AsyncMock(return_value=None)),
        patch.object(conversations.ConversationService, "upsert_grant", new=AsyncMock()) as upsert_mock,
    ):
        response = client.put(
            "/conversations/conv_1/grants",
            json={"grantee_type": "tenant", "grantee_id": "ignored", "access_level": "editor"},
        )

    assert response.status_code == 400
    assert "Tenant-wide grants must be viewer access" in response.json()["detail"]
    upsert_mock.assert_not_awaited()


def test_upsert_conversation_grant_rejects_owner_grant_downgrade():
    app = _build_test_app(_test_user)
    client = TestClient(app)

    with (
        patch.object(conversations, "require_conversation_access", new=AsyncMock(return_value=None)),
        patch.object(
            conversations.ConversationService,
            "upsert_grant",
            new=AsyncMock(side_effect=ValueError("Owner grants cannot be changed through conversation grant upserts")),
        ) as upsert_mock,
    ):
        response = client.put(
            "/conversations/conv_1/grants",
            json={
                "grantee_type": "user",
                "grantee_id": canonical_test_user_id("auth0|user_test"),
                "access_level": "viewer",
            },
        )

    assert response.status_code == 400
    assert "Owner grants cannot be changed" in response.json()["detail"]
    upsert_mock.assert_awaited_once_with(
        conversation_id="conv_1",
        grantee_type="user",
        grantee_id=canonical_test_user_id("auth0|user_test"),
        access_level="viewer",
        grant_source="direct_share",
        granted_by_user_id=canonical_test_user_id("auth0|user_test"),
    )


def test_revoke_conversation_grant_rejects_owner_grant():
    app = _build_test_app(_test_user)
    client = TestClient(app)
    owner_grant = _make_grant(
        grant_id="grant_owner",
        access_level="owner",
        grant_source="owner",
        grantee_id=canonical_test_user_id("auth0|user_test"),
        granted_by_user_id=canonical_test_user_id("auth0|user_test"),
    )

    with (
        patch.object(conversations, "require_conversation_access", new=AsyncMock(return_value=None)),
        patch.object(
            conversations.ConversationService,
            "list_grants",
            new=AsyncMock(return_value=[owner_grant]),
        ),
        patch.object(conversations.ConversationService, "revoke_grant", new=AsyncMock()) as revoke_mock,
    ):
        response = client.delete("/conversations/conv_1/grants/grant_owner")

    assert response.status_code == 400
    assert "Owner grants cannot be revoked" in response.json()["detail"]
    revoke_mock.assert_not_awaited()


def test_conversation_artifacts_list_published_artifacts_and_gate_tenant_scope_on_admin():
    principal = _test_user()
    client = TestClient(_build_test_app(lambda: principal))
    now = datetime.now(timezone.utc)
    published = ArtifactData(
        id="art_review",
        conversation_id="conv_123",
        artifact_type="draft_email",
        content={"subject": "Review me"},
        state={},
        created_by_part_id="call_1",
        updated_by_part_id=principal.user_id,
        created_at=now,
        updated_at=now,
    )
    with (
        patch.object(
            conversations, "require_conversation_access", new=AsyncMock(side_effect=HTTPException(404))
        ) as access,
        patch.object(
            conversations.ConversationService, "get_conversation", new=AsyncMock(return_value=object())
        ) as get_chat,
        patch.object(
            conversations.ArtifactService,
            "list_listed_conversation_artifacts",
            new=AsyncMock(return_value=[published]),
        ) as read,
    ):
        assert client.get("/conversations/conv_123/artifacts?scope=tenant").status_code == 403
        read.assert_not_awaited()
        principal = principal.model_copy(update={"token_scopes": ["agentflow:admin"]})
        response = client.get("/conversations/conv_123/artifacts?scope=tenant&limit=7")
        assert response.status_code == 200
        assert [artifact["id"] for artifact in response.json()] == ["art_review"]
        read.assert_awaited_once_with("conv_123", limit=7)
        over_cap = 501  # the route's le=500 cap, plus one
        assert client.get(f"/conversations/conv_123/artifacts?scope=tenant&limit={over_cap}").status_code == 422
        access.assert_not_awaited()
        assert client.get("/conversations/conv_123/artifacts").status_code == 404
        get_chat.return_value = None
        assert client.get("/conversations/missing/artifacts?scope=tenant").status_code == 404
        assert read.await_count == 1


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
    assert body["owner_user_id"] == canonical_test_user_id("auth0|user_test")
    assert body["is_active"] is True
    assert body["metadata"] == {"source": "sidebar"}
    assert "updated_at" in body
    assert "created_at" in body
    assert "messages" not in body


def test_get_conversation_tenant_scope_skips_user_grants():
    app = _build_test_app(_test_admin_user)
    client = TestClient(app)
    conv = _make_conversation(conversation_id="conv_tenant_meta")
    tenant_guard = AsyncMock(return_value=True)
    visible_guard = AsyncMock(side_effect=AssertionError("tenant reads must not use user grants"))
    get_conversation_mock = AsyncMock(return_value=conv)

    with (
        patch.object(conversations, "is_tenant_admin_principal", new=tenant_guard),
        patch.object(conversations, "require_conversation_access", new=visible_guard),
        patch.object(conversations.ConversationService, "get_conversation", new=get_conversation_mock),
        patch.object(conversations.ConversationService, "get_attention_status", new=AsyncMock(return_value=None)),
    ):
        response = client.get("/conversations/conv_tenant_meta", params={"scope": "tenant"})

    assert response.status_code == 200
    tenant_guard.assert_awaited_once()
    visible_guard.assert_not_awaited()
    get_conversation_mock.assert_awaited_once_with("conv_tenant_meta", user_id=None)


def test_list_conversation_messages_returns_flat_user_and_assistant_rows():
    app = _build_test_app(_test_user)
    client = TestClient(app)
    visible_parts = [
        _make_part(part_id="p_user", conversation_id="conv_msgs", part_type="user", seq=0, content="Hi"),
        _make_part(
            part_id="p_agent",
            conversation_id="conv_msgs",
            part_type="agent_text",
            seq=1,
            content="Hello",
        ),
    ]

    with (
        patch.object(conversations, "require_conversation_access", new=AsyncMock(return_value=None)),
        patch.object(
            conversations.ConversationService,
            "list_conversation_message_parts",
            new=AsyncMock(return_value=(visible_parts, len(visible_parts))),
        ),
        patch.object(conversations.ConversationService, "list_runs", new=AsyncMock(return_value=[])),
    ):
        response = client.get("/conversations/conv_msgs/messages")

    assert response.status_code == 200
    body = response.json()
    assert body["total"] == 2
    assert [(message["role"], message["content"]) for message in body["messages"]] == [
        ("user", "Hi"),
        ("assistant", "Hello"),
    ]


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


def test_create_conversation_persists_server_generated_handle():
    app = _build_test_app(_test_user)
    client = TestClient(app)

    conv = _make_conversation(conversation_id="conv_sdk_generated", title="SDK", agent_id="agent_123")
    create_mock = AsyncMock(return_value=conv)

    with (
        _mock_agent_lookup("agent_123"),
        patch.object(conversations.ConversationService, "create_conversation", new=create_mock),
    ):
        response = client.post(
            "/conversations",
            json={
                "agent_id": "agent_123",
                "title": "SDK",
                "metadata": {"source": "sdk"},
            },
        )

    assert response.status_code == 200
    body = response.json()
    assert body["created"] is True
    assert body["conversation"]["id"] == "conv_sdk_generated"
    create_mock.assert_awaited_once()
    assert create_mock.await_args.kwargs["owner_user_id"] == canonical_test_user_id("auth0|user_test")
    # Server-generated id; callers cannot supply one.
    assert "conversation_id" not in create_mock.await_args.kwargs


def test_create_conversation_dedups_on_origin_type_and_origin_id():
    app = _build_test_app(_test_user)
    client = TestClient(app)

    conv = _make_conversation(conversation_id="conv_dedup", agent_id="agent_42", origin_type="workflow_chat")
    access_mock = AsyncMock(return_value=None)
    dedup_mock = AsyncMock(return_value=(conv, False))
    sync_mock = AsyncMock(return_value=None)
    sync_refs_mock = AsyncMock(return_value=None)

    with (
        _mock_agent_lookup("agent_42"),
        patch.object(conversations.ConversationService, "get_or_create_conversation_by_origin", new=dedup_mock) as _,
        patch.object(conversations.ConversationService, "sync_managed_access_grants", new=sync_mock),
        patch.object(conversations.ConversationService, "sync_context_refs", new=sync_refs_mock),
        patch("agentflow_core.app.endpoints.conversations.require_conversation_access", new=access_mock),
    ):
        response = client.post(
            "/conversations",
            json={
                "agent_id": "agent_42",
                "origin_type": "workflow_chat",
                "origin_id": "journey:node:record",
                "origin_metadata": {"surface": "day_at_a_glance"},
                "conversation_access": {"visibility": "private", "shares": []},
                "context_refs": [
                    {
                        "ref_system": "contoso",
                        "ref_type": "journey",
                        "ref_id": "journey-123",
                        "relationship": "workflow",
                    }
                ],
            },
        )

    assert response.status_code == 200
    body = response.json()
    assert body["created"] is False
    assert body["conversation"]["id"] == "conv_dedup"
    dedup_mock.assert_awaited_once()
    assert dedup_mock.await_args.kwargs["origin_type"] == "workflow_chat"
    assert dedup_mock.await_args.kwargs["origin_id"] == "journey:node:record"
    assert dedup_mock.await_args.kwargs["origin_metadata"] == {"surface": "day_at_a_glance"}
    assert dedup_mock.await_args.kwargs["agent_id"] == "agent_42"
    access_mock.assert_awaited_once_with(
        "conv_dedup", canonical_test_user_id("auth0|user_test"), required_access_level="editor"
    )
    sync_mock.assert_awaited_once_with(
        conversation_id="conv_dedup",
        access_grants=[],
        managed_sources=conversations.CONVERSATION_ACCESS_MANAGED_GRANT_SOURCES,
    )
    sync_refs_mock.assert_awaited_once_with(
        conversation_id="conv_dedup",
        context_refs=[
            {
                "ref_system": "contoso",
                "ref_type": "journey",
                "ref_id": "journey-123",
                "relationship": "workflow",
            }
        ],
    )


def test_create_conversation_dedup_defaults_to_main_agent_database_id():
    app = _build_test_app(_test_user)
    client = TestClient(app)

    conv = _make_conversation(conversation_id="conv_dedup", agent_id="agent_main_db", origin_type="workflow_chat")
    dedup_mock = AsyncMock(return_value=(conv, True))

    with (
        patch.object(
            conversations,
            "require_main_agent",
            new=AsyncMock(return_value=SimpleNamespace(_db_agent_id="agent_main_db")),
        ),
        patch.object(conversations.ConversationService, "get_or_create_conversation_by_origin", new=dedup_mock),
    ):
        response = client.post(
            "/conversations",
            json={
                "origin_type": "workflow_chat",
                "origin_id": "journey:node:record",
            },
        )

    assert response.status_code == 200
    body = response.json()
    assert body["created"] is True
    assert body["conversation"]["agent_id"] == "agent_main_db"
    dedup_mock.assert_awaited_once()
    assert dedup_mock.await_args.kwargs["agent_id"] == "agent_main_db"


def test_create_conversation_dedup_requires_editor_for_explicit_empty_context_refs():
    app = _build_test_app(_test_user)
    client = TestClient(app)

    conv = _make_conversation(conversation_id="conv_dedup", agent_id="agent_42", origin_type="workflow_chat")
    access_mock = AsyncMock(return_value=None)
    dedup_mock = AsyncMock(return_value=(conv, False))
    sync_refs_mock = AsyncMock(return_value=None)

    with (
        _mock_agent_lookup("agent_42"),
        patch.object(conversations.ConversationService, "get_or_create_conversation_by_origin", new=dedup_mock),
        patch.object(conversations.ConversationService, "sync_context_refs", new=sync_refs_mock),
        patch("agentflow_core.app.endpoints.conversations.require_conversation_access", new=access_mock),
    ):
        response = client.post(
            "/conversations",
            json={
                "agent_id": "agent_42",
                "origin_type": "workflow_chat",
                "origin_id": "journey:node:record",
                "context_refs": [],
            },
        )

    assert response.status_code == 200
    access_mock.assert_awaited_once_with(
        "conv_dedup", canonical_test_user_id("auth0|user_test"), required_access_level="editor"
    )
    sync_refs_mock.assert_awaited_once_with(conversation_id="conv_dedup", context_refs=[])


def test_create_conversation_rejects_deduped_wrong_agent_scope():
    app = _build_test_app(_test_user)
    app.add_exception_handler(ApiError, api_error_handler)  # the body production renders
    client = TestClient(app)

    conv = _make_conversation(conversation_id="conv_dedup", agent_id="agent_other", origin_type="workflow_chat")
    dedup_mock = AsyncMock(return_value=(conv, False))

    with (
        _mock_agent_lookup("agent_42"),
        patch.object(conversations.ConversationService, "get_or_create_conversation_by_origin", new=dedup_mock),
        patch(
            "agentflow_core.app.endpoints.conversations.require_conversation_access", new=AsyncMock(return_value=None)
        ),
    ):
        response = client.post(
            "/conversations",
            json={
                "agent_id": "agent_42",
                "origin_type": "workflow_chat",
                "origin_id": "journey:node:record",
            },
        )

    assert response.status_code == 409
    assert response.json()["detail"]["error_code"] == "conversation_agent_mismatch"
    assert "belongs to agent agent_other" in response.json()["detail"]["message"]
    assert response.headers["X-AgentFlow-Error-Code"] == "conversation_agent_mismatch"


def test_create_conversation_rejects_deduped_unscoped_conversation():
    app = _build_test_app(_test_user)
    app.add_exception_handler(ApiError, api_error_handler)  # the body production renders
    client = TestClient(app)

    conv = _make_conversation(conversation_id="conv_dedup", agent_id=None, origin_type="workflow_chat")
    dedup_mock = AsyncMock(return_value=(conv, False))

    with (
        _mock_agent_lookup("agent_42"),
        patch.object(conversations.ConversationService, "get_or_create_conversation_by_origin", new=dedup_mock),
        patch(
            "agentflow_core.app.endpoints.conversations.require_conversation_access", new=AsyncMock(return_value=None)
        ),
    ):
        response = client.post(
            "/conversations",
            json={
                "agent_id": "agent_42",
                "origin_type": "workflow_chat",
                "origin_id": "journey:node:record",
            },
        )

    assert response.status_code == 409
    assert response.json()["detail"]["error_code"] == "conversation_agent_mismatch"
    assert "is not associated with an agent" in response.json()["detail"]["message"]
    assert response.headers["X-AgentFlow-Error-Code"] == "conversation_agent_mismatch"


def test_list_conversation_messages_returns_flat_user_assistant_page():
    app = _build_test_app(_test_user)
    client = TestClient(app)

    parts = [
        _make_part(part_id="p_user", part_type="user", seq=0, content="Hi"),
        _make_part(
            part_id="p_hidden_seed",
            part_type="user",
            seq=1,
            content="Internal background follow-up seed.",
            extra_metadata={"ui_hidden": True},
        ),
        _make_part(part_id="p_agent", part_type="agent_text", seq=2, content="Hello"),
        _make_part(
            part_id="p_nested",
            part_type="agent_text",
            seq=3,
            content="Nested child text.",
            parent_call_id="sub_call_1",
        ),
    ]
    list_mock = AsyncMock(return_value=(parts, 25))

    with (
        patch.object(conversations, "require_conversation_access", new=AsyncMock(return_value=None)),
        patch.object(
            conversations.ConversationService,
            "list_conversation_message_parts",
            new=list_mock,
        ),
        patch.object(conversations.ConversationService, "list_runs", new=AsyncMock(return_value=[])),
    ):
        response = client.get("/conversations/conv_1/messages", params={"limit": 10, "offset": 20})

    assert response.status_code == 200
    body = response.json()
    assert body["total"] == 25
    assert body["limit"] == 10
    assert body["offset"] == 20
    assert [(message["id"], message["role"], message["content"]) for message in body["messages"]] == [
        ("p_user", "user", "Hi"),
        ("p_agent", "assistant", "Hello"),
    ]
    list_mock.assert_awaited_once_with("conv_1", limit=11, after_seq=None, legacy_offset=20)


def test_add_conversation_message_uses_shared_seq_and_duplicate_contract():
    app = _build_test_app(_test_user)
    client = TestClient(app)

    part = _make_part(part_id="msg_123", part_type="user", seq=7, content="Manual note")
    persist_mock = AsyncMock(return_value=(8, None))
    get_part_mock = AsyncMock(return_value=part)

    with (
        patch.object(conversation_views, "require_conversation_access", new=AsyncMock(return_value=None)),
        patch.object(
            conversations.ConversationService,
            "get_conversation",
            new=AsyncMock(return_value=_make_conversation(conversation_id="conv_1")),
        ),
        patch(
            "agentflow_core.app.endpoints.chat_message_persistence.reserve_seq_and_persist_user_message",
            new=persist_mock,
        ),
        patch("agentflow_core.app.endpoints.conversations.reserve_seq_and_persist_user_message", new=persist_mock),
        patch.object(conversations.ConversationService, "get_conversation_part", new=get_part_mock),
    ):
        response = client.post(
            "/conversations/conv_1/messages",
            json={"role": "user", "content": "Manual note", "message_id": "msg_123", "metadata": {"source": "sdk"}},
        )

    assert response.status_code == 200
    body = response.json()
    assert body["id"] == "msg_123"
    assert body["role"] == "user"
    persist_mock.assert_awaited_once_with(
        conversation_id="conv_1",
        content="Manual note",
        message_id="msg_123",
        extra_metadata={"source": "sdk"},
        log_label="manual conversation",
    )
    get_part_mock.assert_awaited_once_with("msg_123")

    # A manual message cannot manufacture an internal receipt/result through its metadata.
    for reserved_key in ("child_notice_receipt", "_child_notice_result"):
        rejected = client.post(
            "/conversations/conv_1/messages",
            json={"role": "user", "content": "Manual note", "metadata": {reserved_key: True}},
        )
        assert rejected.status_code == 422
        assert rejected.json()["detail"][0]["loc"] == ["body", "metadata"]
    assert persist_mock.await_count == 1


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
        call_id="p2",
        feedback="thumbs_up",
        feedback_updated_at=feedback_updated_at,
    )
    markers = [
        _make_marker(
            marker_id=f"cm_review_t1_{index}",
            conversation_id="conv_t1",
            kind="needs_review",
        )
        for index in range(201)
    ]

    metric = _make_metric(
        call_id="p2",
        custom_metrics={
            "primary_provider": "openai",
            "primary_model": "openai/gpt-5.4",
            "primary_input_tokens": 1200,
            "primary_output_tokens": 25,
            "primary_total_tokens": 1225,
            "primary_context_window_size": 1_050_000,
            "primary_context_usage_percentage": 0.12,
            CONTEXT_USAGE_SUMMARY_METRIC_KEY: {
                "version": 1,
                "context_window_tokens": 1_050_000,
                "detail_available": True,
                "categories": [
                    {"id": "prompt_blocks", "label": "Prompt blocks", "tokens": 900, "item_count": 3},
                    {"id": "tools", "label": "Tools", "tokens": 300, "item_count": 12},
                ],
            },
        },
    )

    runs = [
        _make_run(run_id=f"run_recent_{index}", conversation_id="conv_t1", status="completed") for index in range(500)
    ]
    older_run = _make_run(run_id="run_old", conversation_id="conv_t1", status="completed")
    older_run.root_call_id = "p2"
    older_run.metadata = {"agent_id": "slack-agent"}
    runs.append(older_run)

    async def load_timeline(_conversation_id, *, run_limit, **_kwargs):
        return ConversationTimelineData(
            conv, [metric], [], [user_part, agent_part], markers, runs if run_limit is None else runs[:run_limit]
        )

    mock_db = AsyncMock()
    mock_db.get_conversation_timeline_data = AsyncMock(side_effect=load_timeline)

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
            "get_attention_status",
            new=AsyncMock(side_effect=AssertionError("timeline status must derive from returned markers")),
        ),
    ):
        response = client.get("/conversations/conv_t1/timeline")

    assert response.status_code == 200
    body = response.json()
    assert "conversation" in body
    assert body["conversation"]["id"] == "conv_t1"
    assert body["conversation"]["attention_status"] == "needs_review"
    assert len(body["markers"]) == 201
    assert body["markers"][0]["id"] == "cm_review_t1_0"
    assert body["markers"][-1]["id"] == "cm_review_t1_200"
    assert "messages" in body
    assistant_message = next(msg for msg in body["messages"] if msg["role"] == "assistant")
    assert assistant_message["metadata"]["agent_id"] == "slack-agent"
    assert assistant_message["feedback"] == "thumbs_up"
    assert assistant_message["feedback_updated_at"] == feedback_updated_at.isoformat()
    context_usage = assistant_message["metadata"]["context_usage"]
    assert context_usage["input_tokens"] == 1200
    assert context_usage["context_window_tokens"] == 1_050_000
    assert context_usage["categories"] == [
        {"id": "prompt_blocks", "label": "Prompt blocks", "tokens": 900, "item_count": 3},
        {"id": "tools", "label": "Tools", "tokens": 300, "item_count": 12},
    ]


def test_get_conversation_timeline_tenant_scope_skips_user_grants():
    app = _build_test_app(_test_admin_user)
    client = TestClient(app)
    conv = _make_conversation(conversation_id="conv_tenant_timeline")
    mock_db = AsyncMock()
    mock_db.get_conversation_timeline_data = AsyncMock(return_value=ConversationTimelineData(conv, [], [], [], [], []))
    tenant_guard = AsyncMock(return_value=True)
    visible_guard = AsyncMock(side_effect=AssertionError("tenant reads must not use user grants"))

    with (
        patch.object(conversations, "is_tenant_admin_principal", new=tenant_guard),
        patch.object(conversations, "require_conversation_access", new=visible_guard),
        patch.object(conversations.ConversationService, "get_conversation", new=AsyncMock(return_value=conv)),
        patch.object(conversations, "get_database", new=AsyncMock(return_value=mock_db)),
    ):
        response = client.get(
            "/conversations/conv_tenant_timeline/timeline",
            params={"scope": "tenant"},
        )

    assert response.status_code == 200
    tenant_guard.assert_awaited_once()
    visible_guard.assert_not_awaited()
    assert mock_db.get_conversation_timeline_data.await_args.kwargs["require_user_grant"] is False


def test_personal_runtime_timeline_keeps_its_signed_partition_despite_advisory_headers(monkeypatch):
    from agentflow_core.app.endpoints import execution_principal
    from agentflow_core.context.tool_context import set_auth_principal

    frozen_partition = "scope:v1:sha256:" + "a" * 64
    principal = _test_user().model_copy(
        update={
            "token_use": "runtime_session",
            "token_claims": {"scope_partition_enforced": True, "scope_partition": frozen_partition},
        }
    )

    async def signed_user():
        set_auth_principal(principal)
        return principal

    monkeypatch.setattr(execution_principal.config_settings, "RUNTIME_SCOPE_PARTITIONING_ENABLED", False)
    app = _build_test_app(signed_user)
    conv = _make_conversation(conversation_id="conv_signed_partition")
    db = AsyncMock()
    db.get_conversation_timeline_data.return_value = ConversationTimelineData(conv, [], [], [], [], [])
    with patch.object(conversations, "get_database", AsyncMock(return_value=db)):
        response = TestClient(app).get(
            "/conversations/conv_signed_partition/timeline",
            headers={
                "x-agentflow-scope-provider": "untrusted",
                "x-agentflow-scope-type": "account",
                "x-agentflow-scope-id": "sibling-account",
            },
        )
    assert response.status_code == 200, response.text
    assert response.json()["conversation"]["id"] == "conv_signed_partition"
    assert db.get_conversation_timeline_data.await_args.kwargs["scope_partition_key"] == frozen_partition
    assert db.get_conversation_timeline_data.await_args.kwargs["require_user_grant"] is True


async def test_conversation_stream_events_rehydrates_finished_timeline_and_stops(
    monkeypatch,
):
    conv = _make_conversation(conversation_id="conv_stream_done")
    user_part = _make_part(part_id="p_user", conversation_id="conv_stream_done", part_type="user", seq=0, content="Hi")
    agent_part = _make_part(
        part_id="p_agent",
        conversation_id="conv_stream_done",
        part_type="agent_text",
        seq=1,
        content="Finished answer",
        status="completed",
        extra_metadata={"stream_state": "completed", "partial": False},
    )
    run = _make_run(conversation_id="conv_stream_done", status="completed")

    mock_db = AsyncMock()
    mock_db.get_conversation_metrics = AsyncMock(return_value=[])
    _mock_recovery_source(mock_db, monkeypatch)
    mock_db.get_conversation_attachments = AsyncMock(return_value=[])
    mock_db.has_pending_root_wake = AsyncMock(return_value=False)
    mock_db.get_conversation_parts_stats = AsyncMock(
        return_value={
            "type_counts": {},
            "total": 2,
            "latest_time": agent_part.started_at,
            "max_seq": 1,
            "streaming_text_count": 0,
            "streaming_text_signature": None,
            "pending_collaboration": False,
        }
    )

    async def fake_list_runs(*args, **kwargs):
        status = kwargs.get("status")
        statuses = kwargs.get("statuses")
        if statuses is not None:
            return [run] if run.status in statuses else []
        return [run] if status is None or run.status == status else []

    with (
        patch.object(conversation_streams, "verify_conversation_access", new=AsyncMock(return_value=True)),
        patch.object(conversations.ConversationService, "get_conversation", new=AsyncMock(return_value=conv)),
        patch.object(
            conversations.ConversationService,
            "get_conversation_parts",
            new=AsyncMock(return_value=[user_part, agent_part]),
        ),
        patch.object(conversations.ConversationService, "list_runs", new=fake_list_runs),
        patch.object(conversations.ConversationService, "list_markers", new=AsyncMock(return_value=[])),
        patch.object(conversation_streams, "get_database", new=AsyncMock(return_value=mock_db)),
    ):
        events = [
            event
            async for event in conversation_streams._conversation_stream_events(
                "conv_stream_done",
                canonical_test_user_id("auth0|user_test"),
                poll_interval=0,
            )
        ]

    assert [event["type"] for event in events] == ["conversation_snapshot", "conversation_stream_complete"]
    snapshot = events[0]["content"]
    assistant_message = next(message for message in snapshot["messages"] if message["role"] == "assistant")
    assert assistant_message["content"] == "Finished answer"
    assert snapshot["is_active"] is False
    assert snapshot["conversation"]["has_active_generation"] is False
    assert snapshot["active_run_ids"] == []
    assert snapshot["runs"][0]["status"] == "completed"


def _mock_recovery_source(db, monkeypatch):
    async def read(owner, conversation_id, previous=None):
        assert owner is db
        parts = await conversations.ConversationService.get_conversation_parts(
            conversation_id, limit=None, omit_summarized_tool_output=True
        )
        metrics = await db.get_conversation_metrics(conversation_id)
        return ConversationRecoverySource(
            database_owner=db,
            database_name="fixture",
            conversation_id=conversation_id,
            snapshot="1:1:",
            parts={part.id: part for part in parts},
            metrics={metric.id: metric for metric in metrics},
            runs={
                run.id: run for run in await conversations.ConversationService.list_runs(conversation_id, limit=None)
            },
            hydrated_parts=parts,
        )

    monkeypatch.setattr(conversation_streams, "get_conversation_recovery_source", AsyncMock(side_effect=read))
    db.get_conversation_stream_change_token = AsyncMock(return_value={"revision": 0})


async def test_conversation_stream_waits_for_pending_guardrail_replacement(
    monkeypatch,
):
    conv = _make_conversation(conversation_id="conv_guardrail_pending")
    user_part = _make_part(
        part_id="p_guardrail_user",
        conversation_id="conv_guardrail_pending",
        part_type="user",
        seq=0,
        content="Write an unrelated pirate limerick.",
    )
    cancelled_part = _make_part(
        part_id="p_guardrail_assistant",
        conversation_id="conv_guardrail_pending",
        part_type="agent_text",
        seq=1,
        content="",
        status="completed",
    )
    blocked_part = _make_part(
        part_id="p_guardrail_assistant",
        conversation_id="conv_guardrail_pending",
        part_type="agent_text",
        seq=1,
        content=("This response was blocked because the request appears unrelated to this workspace or agent task."),
        status="completed",
        extra_metadata={"guardrail_block": True, "guardrail_label": "off_topic"},
    )
    pending_run = _make_run(conversation_id="conv_guardrail_pending", status="cancelled")
    pending_run.metadata = {
        "guardrails": {
            "evaluations": {
                "prompt:background": {"status": "block_pending", "evaluated_at": utc_now_naive().isoformat()}
            }
        }
    }
    blocked_run = _make_run(conversation_id="conv_guardrail_pending", status="cancelled")
    blocked_run.metadata = {"guardrails": {"evaluations": {"prompt:background": {"status": "blocked"}}}}

    part_snapshots = [
        [user_part, cancelled_part],
        [user_part, blocked_part],
    ]
    run_snapshots = [[pending_run], [blocked_run]]
    state = {"index": 0}

    async def fake_get_conversation_parts(*args, **kwargs):
        return part_snapshots[state["index"]]

    async def fake_list_runs(*args, **kwargs):
        runs = run_snapshots[state["index"]]
        statuses = kwargs.get("statuses")
        if statuses is not None:
            return [run for run in runs if run.status in statuses]
        status = kwargs.get("status")
        return runs if status is None else [run for run in runs if run.status == status]

    async def advance_stream(_cursor, **_kwargs):
        state["index"] += 1

    async def fake_get_conversation_parts_stats(_conversation_id):
        parts = part_snapshots[state["index"]]
        return {
            "type_counts": {},
            "total": len(parts),
            "latest_time": max((part.started_at for part in parts if part.started_at), default=None),
            "max_seq": max((part.seq for part in parts), default=0),
            "streaming_text_count": 0,
            "streaming_text_signature": None,
            "pending_collaboration": False,
        }

    mock_db = AsyncMock()
    mock_db.get_conversation_metrics = AsyncMock(return_value=[])
    _mock_recovery_source(mock_db, monkeypatch)
    mock_db.get_conversation_attachments = AsyncMock(return_value=[])
    mock_db.has_pending_root_wake = AsyncMock(return_value=False)
    mock_db.get_conversation_stream_change_token = AsyncMock(
        side_effect=lambda _, **_kwargs: {"revision": state["index"]}
    )
    mock_db.get_conversation_parts_stats = fake_get_conversation_parts_stats

    with (
        patch.object(conversation_streams, "verify_conversation_access", new=AsyncMock(return_value=True)),
        patch.object(conversations.ConversationService, "get_conversation", new=AsyncMock(return_value=conv)),
        patch.object(conversations.ConversationService, "get_conversation_parts", new=fake_get_conversation_parts),
        patch.object(conversations.ConversationService, "list_runs", new=fake_list_runs),
        patch.object(conversations.ConversationService, "list_markers", new=AsyncMock(return_value=[])),
        patch.object(conversation_streams, "get_database", new=AsyncMock(return_value=mock_db)),
        patch.object(conversation_streams, "wait_for_conversation_stream_change", new=advance_stream),
    ):
        events = [
            event
            async for event in conversation_streams._conversation_stream_events(
                "conv_guardrail_pending",
                canonical_test_user_id("auth0|user_test"),
                poll_interval=0.01,
            )
        ]

    assert [event["type"] for event in events] == [
        "conversation_snapshot",
        "conversation_update",
        "conversation_stream_complete",
    ]
    assert events[0]["content"]["is_active"] is True
    assert events[0]["content"]["conversation"]["has_active_generation"] is False
    assert events[1]["content"]["delta"]["messages"][0]["content"].startswith("This response was blocked")
    assert events[1]["content"]["delta"]["is_active"] is False


@pytest.mark.parametrize("goal_status", ["in_progress", "paused"])
async def test_conversation_stream_events_waits_for_open_goal_before_completing(monkeypatch, goal_status: str):
    active_goal_conv = _make_conversation(
        conversation_id="conv_stream_goal_watch",
        metadata={
            GOAL_METADATA_ACTIVE_ID_KEY: "goal_1",
            GOAL_METADATA_ACTIVE_STATUS_KEY: goal_status,
            GOAL_METADATA_ACTIVE_VERSION_KEY: 1,
        },
        replay_version=1,
    )
    completed_goal_conv = _make_conversation(
        conversation_id="conv_stream_goal_watch",
        metadata={},
        replay_version=2,
    )
    user_part = _make_part(
        part_id="p_user",
        conversation_id="conv_stream_goal_watch",
        part_type="user",
        seq=0,
        content="Finish the goal",
    )
    run = _make_run(conversation_id="conv_stream_goal_watch", status="completed")
    conversation_snapshots = [active_goal_conv, completed_goal_conv]
    state = {"index": 0, "sleep_count": 0}

    async def fake_get_conversation(_conversation_id):
        return conversation_snapshots[state["index"]]

    async def fake_list_runs(*args, **kwargs):
        status = kwargs.get("status")
        statuses = kwargs.get("statuses")
        if statuses is not None:
            return [run] if run.status in statuses else []
        return [run] if status is None or run.status == status else []

    async def advance_stream(_cursor, **_kwargs):
        state["sleep_count"] += 1
        state["index"] = min(state["index"] + 1, len(conversation_snapshots) - 1)

    async def fake_get_conversation_parts_stats(_conversation_id):
        return {
            "type_counts": {},
            "total": 1,
            "latest_time": user_part.started_at,
            "max_seq": 0,
            "streaming_text_count": 0,
            "streaming_text_signature": None,
            "pending_collaboration": False,
        }

    mock_db = AsyncMock()
    mock_db.get_conversation_metrics = AsyncMock(return_value=[])
    _mock_recovery_source(mock_db, monkeypatch)
    mock_db.get_conversation_attachments = AsyncMock(return_value=[])
    mock_db.has_pending_root_wake = AsyncMock(return_value=False)
    mock_db.get_conversation_stream_change_token = AsyncMock(
        side_effect=lambda _, **_kwargs: {"revision": state["index"]}
    )
    mock_db.get_conversation_parts_stats = fake_get_conversation_parts_stats

    with (
        patch.object(conversation_streams, "verify_conversation_access", new=AsyncMock(return_value=True)),
        patch.object(conversations.ConversationService, "get_conversation", new=fake_get_conversation),
        patch.object(
            conversations.ConversationService,
            "get_conversation_parts",
            new=AsyncMock(return_value=[user_part]),
        ),
        patch.object(conversations.ConversationService, "list_runs", new=fake_list_runs),
        patch.object(conversations.ConversationService, "list_markers", new=AsyncMock(return_value=[])),
        patch.object(conversation_streams, "get_database", new=AsyncMock(return_value=mock_db)),
        patch.object(conversation_streams, "wait_for_conversation_stream_change", new=advance_stream),
    ):
        events = [
            event
            async for event in conversation_streams._conversation_stream_events(
                "conv_stream_goal_watch",
                canonical_test_user_id("auth0|user_test"),
                poll_interval=0.01,
                watch_goal=True,
            )
        ]

    assert [event["type"] for event in events] == [
        "conversation_snapshot",
        "conversation_update",
        "conversation_stream_complete",
    ]
    assert state["sleep_count"] == 1
    assert events[0]["content"]["is_active"] is False
    assert events[0]["content"]["conversation"]["metadata"][GOAL_METADATA_ACTIVE_ID_KEY] == "goal_1"
    assert events[1]["content"]["delta"]["conversation"]["metadata"] == {}


async def test_conversation_stream_events_does_not_wait_for_terminal_goal_summary(
    monkeypatch,
):
    conv = _make_conversation(
        conversation_id="conv_stream_inactive_goal_watch",
        metadata={
            GOAL_METADATA_ACTIVE_ID_KEY: "goal_1",
            GOAL_METADATA_ACTIVE_STATUS_KEY: "cancelled",
            GOAL_METADATA_ACTIVE_VERSION_KEY: 1,
        },
    )
    user_part = _make_part(
        part_id="p_user",
        conversation_id="conv_stream_inactive_goal_watch",
        part_type="user",
        seq=0,
        content="Cancel the goal",
    )
    run = _make_run(conversation_id="conv_stream_inactive_goal_watch", status="completed")
    mock_db = AsyncMock()
    mock_db.get_conversation_metrics = AsyncMock(return_value=[])
    _mock_recovery_source(mock_db, monkeypatch)
    mock_db.get_conversation_attachments = AsyncMock(return_value=[])
    mock_db.has_pending_root_wake = AsyncMock(return_value=False)
    mock_db.get_conversation_parts_stats = AsyncMock(
        return_value={
            "type_counts": {},
            "total": 1,
            "latest_time": user_part.started_at,
            "max_seq": 0,
            "streaming_text_count": 0,
            "streaming_text_signature": None,
            "pending_collaboration": False,
        }
    )

    async def fake_list_runs(*args, **kwargs):
        status = kwargs.get("status")
        statuses = kwargs.get("statuses")
        if statuses is not None:
            return [run] if run.status in statuses else []
        return [run] if status is None or run.status == status else []

    sleep_mock = AsyncMock()
    with (
        patch.object(conversation_streams, "verify_conversation_access", new=AsyncMock(return_value=True)),
        patch.object(conversations.ConversationService, "get_conversation", new=AsyncMock(return_value=conv)),
        patch.object(
            conversations.ConversationService,
            "get_conversation_parts",
            new=AsyncMock(return_value=[user_part]),
        ),
        patch.object(conversations.ConversationService, "list_runs", new=fake_list_runs),
        patch.object(conversations.ConversationService, "list_markers", new=AsyncMock(return_value=[])),
        patch.object(conversation_streams, "get_database", new=AsyncMock(return_value=mock_db)),
        patch.object(conversation_streams, "wait_for_conversation_stream_change", new=sleep_mock),
    ):
        events = [
            event
            async for event in conversation_streams._conversation_stream_events(
                "conv_stream_inactive_goal_watch",
                canonical_test_user_id("auth0|user_test"),
                poll_interval=0.01,
                watch_goal=True,
            )
        ]

    assert [event["type"] for event in events] == ["conversation_snapshot", "conversation_stream_complete"]
    sleep_mock.assert_not_awaited()


async def test_conversation_stream_snapshot_tracks_active_run_outside_recent_runs(
    monkeypatch,
):
    conv = _make_conversation(conversation_id="conv_stream_many_runs")
    user_part = _make_part(
        part_id="p_user",
        conversation_id="conv_stream_many_runs",
        part_type="user",
        seq=0,
        content="Hi",
    )
    completed_run = _make_run(run_id="run_recent", conversation_id="conv_stream_many_runs", status="completed")
    active_run = _make_run(run_id="run_active", conversation_id="conv_stream_many_runs", status="waiting_for_user")
    markers = [
        _make_marker(
            marker_id=f"cm_reply_many_runs_{index}",
            conversation_id="conv_stream_many_runs",
            kind="needs_reply",
        )
        for index in range(201)
    ]
    list_run_calls: list[dict[str, object]] = []

    async def fake_list_runs(*args, **kwargs):
        list_run_calls.append(kwargs)
        status = kwargs.get("status")
        statuses = kwargs.get("statuses")
        if statuses is not None:
            return [active_run] if active_run.status in statuses else []
        if status is None:
            return [completed_run]
        return [active_run] if status == active_run.status else []

    mock_db = AsyncMock()
    mock_db.get_conversation_metrics = AsyncMock(return_value=[])
    _mock_recovery_source(mock_db, monkeypatch)
    mock_db.get_conversation_attachments = AsyncMock(return_value=[])
    list_markers_mock = AsyncMock(return_value=markers)

    with (
        patch.object(conversations.ConversationService, "get_conversation", new=AsyncMock(return_value=conv)),
        patch.object(
            conversations.ConversationService,
            "get_conversation_parts",
            new=AsyncMock(return_value=[user_part]),
        ),
        patch.object(conversations.ConversationService, "list_runs", new=fake_list_runs),
        patch.object(conversations.ConversationService, "list_markers", new=list_markers_mock),
        patch.object(
            conversations.ConversationService,
            "get_attention_status",
            new=AsyncMock(side_effect=AssertionError("stream status must derive from returned markers")),
        ),
        patch.object(conversation_streams, "get_database", new=AsyncMock(return_value=mock_db)),
    ):
        snapshot = await conversation_streams._build_conversation_stream_snapshot(
            "conv_stream_many_runs",
            canonical_test_user_id("auth0|user_test"),
        )

    assert snapshot["is_active"] is True
    assert snapshot["conversation"]["has_active_generation"] is False
    assert snapshot["conversation"]["attention_status"] == "needs_reply"
    assert snapshot["active_run_ids"] == ["run_active"]
    assert [run["id"] for run in snapshot["runs"]] == ["run_recent", "run_active"]
    assert len(snapshot["markers"]) == 201
    assert snapshot["markers"][0]["id"] == "cm_reply_many_runs_0"
    assert snapshot["markers"][-1]["id"] == "cm_reply_many_runs_200"
    list_markers_mock.assert_awaited_once_with(
        "conv_stream_many_runs",
        user_id=canonical_test_user_id("auth0|user_test"),
        state="active",
        limit=None,
    )
    active_run_limit = conversation_streams.CONVERSATION_STREAM_RUN_LIMIT * len(
        conversation_streams.CONVERSATION_RUN_OPEN_STATUSES
    )
    assert any(
        call.get("statuses") == tuple(conversation_streams.CONVERSATION_RUN_OPEN_STATUSES)
        and call.get("limit") == active_run_limit
        for call in list_run_calls
    )


async def test_conversation_stream_snapshot_reuses_probe_runs_and_markers(
    monkeypatch,
):
    conv = _make_conversation(conversation_id="conv_stream_probe_reuse")
    user_part = _make_part(
        part_id="p_user",
        conversation_id="conv_stream_probe_reuse",
        part_type="user",
        seq=0,
        content="Hi",
    )
    completed_run = _make_run(
        run_id="run_recent",
        conversation_id="conv_stream_probe_reuse",
        status="completed",
    )
    active_run = _make_run(
        run_id="run_active",
        conversation_id="conv_stream_probe_reuse",
        status="waiting_for_user",
    )
    marker = _make_marker(marker_id="cm_probe", conversation_id="conv_stream_probe_reuse")
    # The bounded probe is lifecycle state, not a complete history identity source.
    older_run = _make_run(run_id="run_old", conversation_id=conv.id, status="completed")
    older_run.root_call_id = "old-root"
    older_run.metadata = {"agent_id": "slack-agent"}
    assistant_part = _make_part(
        part_id="old-answer",
        conversation_id=conv.id,
        part_type="agent_text",
        seq=1,
        content="Old answer",
        call_id="old-root",
    )
    list_runs_mock = AsyncMock(return_value=[completed_run, active_run, older_run])
    list_markers_mock = AsyncMock(side_effect=AssertionError("snapshot should reuse probe markers"))
    mock_db = AsyncMock()
    mock_db.get_conversation_metrics = AsyncMock(return_value=[])
    _mock_recovery_source(mock_db, monkeypatch)
    mock_db.get_conversation_attachments = AsyncMock(return_value=[])

    with (
        patch.object(conversations.ConversationService, "get_conversation", new=AsyncMock(return_value=conv)),
        patch.object(
            conversations.ConversationService,
            "get_conversation_parts",
            new=AsyncMock(return_value=[user_part, assistant_part]),
        ),
        patch.object(conversations.ConversationService, "list_runs", new=list_runs_mock),
        patch.object(conversations.ConversationService, "list_markers", new=list_markers_mock),
        patch.object(conversation_streams, "get_database", new=AsyncMock(return_value=mock_db)),
    ):
        snapshot = await conversation_streams._build_conversation_stream_snapshot(
            "conv_stream_probe_reuse",
            canonical_test_user_id("auth0|user_test"),
            run_result=([completed_run, active_run], [active_run]),
            markers=[marker],
        )

    assert snapshot["active_run_ids"] == ["run_active"]
    assert [run["id"] for run in snapshot["runs"]] == ["run_recent", "run_active"]
    assert [item["id"] for item in snapshot["markers"]] == ["cm_probe"]
    assistant = next(message for message in snapshot["messages"] if message["role"] == "assistant")
    assert assistant["metadata"]["agent_id"] == "slack-agent"
    list_runs_mock.assert_awaited_once_with(conv.id, limit=None)
    list_markers_mock.assert_not_awaited()


async def test_conversation_stream_events_catches_up_then_follows_active_updates(
    monkeypatch,
):
    conv = _make_conversation(conversation_id="conv_stream_active")
    user_part = _make_part(
        part_id="p_user",
        conversation_id="conv_stream_active",
        part_type="user",
        seq=0,
        content="Write this",
    )
    first_agent_part = _make_part(
        part_id="p_agent",
        conversation_id="conv_stream_active",
        part_type="agent_text",
        seq=1,
        content="Hel",
        status="streaming",
        extra_metadata={"stream_state": "streaming", "partial": True},
    )
    second_agent_part = _make_part(
        part_id="p_agent",
        conversation_id="conv_stream_active",
        part_type="agent_text",
        seq=1,
        content="Hello",
        status="streaming",
        extra_metadata={"stream_state": "streaming", "partial": True},
    )
    final_agent_part = _make_part(
        part_id="p_agent",
        conversation_id="conv_stream_active",
        part_type="agent_text",
        seq=1,
        content="Hello",
        status="completed",
        extra_metadata={"stream_state": "completed", "partial": False},
    )

    part_snapshots = [
        [user_part, first_agent_part],
        [user_part, second_agent_part],
        [user_part, final_agent_part],
    ]
    running_run = _make_run(conversation_id="conv_stream_active", status="running")
    run_snapshots = [
        [running_run],
        [running_run],
        [_make_run(conversation_id="conv_stream_active", status="completed")],
    ]
    state = {"index": 0}

    async def fake_get_conversation_parts(*args, **kwargs):
        return part_snapshots[state["index"]]

    async def fake_list_runs(*args, **kwargs):
        status = kwargs.get("status")
        statuses = kwargs.get("statuses")
        runs = run_snapshots[state["index"]]
        if statuses is not None:
            return [run for run in runs if run.status in statuses]
        if status is None:
            return runs
        return [run for run in runs if run.status == status]

    async def advance_stream(_cursor, **_kwargs):
        state["index"] += 1

    async def fake_get_conversation_parts_stats(_conversation_id):
        parts = part_snapshots[state["index"]]
        return {
            "type_counts": {},
            "total": len(parts),
            "latest_time": max((part.started_at for part in parts if part.started_at), default=None),
            "max_seq": max((part.seq for part in parts), default=0),
            "streaming_text_count": sum(1 for part in parts if stream_projection.is_streaming_text_part(part)),
            "streaming_text_signature": stream_projection.streaming_text_signature(parts),
            "pending_collaboration": False,
        }

    mock_db = AsyncMock()
    mock_db.get_conversation_metrics = AsyncMock(return_value=[])
    _mock_recovery_source(mock_db, monkeypatch)
    mock_db.get_conversation_attachments = AsyncMock(return_value=[])
    mock_db.has_pending_root_wake = AsyncMock(return_value=False)
    mock_db.get_conversation_stream_change_token = AsyncMock(
        side_effect=lambda _, **_kwargs: {"revision": state["index"]}
    )
    mock_db.get_conversation_parts_stats = fake_get_conversation_parts_stats

    with (
        patch.object(conversation_streams, "verify_conversation_access", new=AsyncMock(return_value=True)),
        patch.object(conversations.ConversationService, "get_conversation", new=AsyncMock(return_value=conv)),
        patch.object(conversations.ConversationService, "get_conversation_parts", new=fake_get_conversation_parts),
        patch.object(conversations.ConversationService, "list_runs", new=fake_list_runs),
        patch.object(conversations.ConversationService, "list_markers", new=AsyncMock(return_value=[])),
        patch.object(conversation_streams, "get_database", new=AsyncMock(return_value=mock_db)),
        patch.object(conversation_streams, "wait_for_conversation_stream_change", new=advance_stream),
    ):
        events = [
            event
            async for event in conversation_streams._conversation_stream_events(
                "conv_stream_active",
                canonical_test_user_id("auth0|user_test"),
                poll_interval=0.01,
            )
        ]

    assert [event["type"] for event in events] == [
        "conversation_snapshot",
        "conversation_update",
        "conversation_update",
        "conversation_stream_complete",
    ]
    contents = [
        next(message for message in events[0]["content"]["messages"] if message["role"] == "assistant")["content"],
        next(message for message in events[1]["content"]["delta"]["messages"] if message["role"] == "assistant")[
            "content"
        ],
        next(message for message in events[2]["content"]["delta"]["messages"] if message["role"] == "assistant")[
            "content"
        ],
    ]
    assert contents == ["Hel", "Hello", "Hello"]
    assert events[0]["content"]["is_active"] is True
    assert events[0]["content"]["conversation"]["has_active_generation"] is True
    assert "snapshot" not in events[0]
    assert "delta" not in events[1]
    assert "messages" not in events[1]["content"]
    assert events[-2]["content"]["delta"]["is_active"] is False
    assert events[-2]["content"]["delta"]["conversation"]["has_active_generation"] is False
    assert events[-2]["content"]["delta"]["runs"][0]["status"] == "completed"


def test_conversation_stream_cursor_seq_accepts_exact_sse_ids():
    assert stream_projection.cursor_seq("12") is None
    assert stream_projection.cursor_seq("seq:13") is None
    assert stream_projection.cursor_seq("prefix:conversation:conv_stream:seq:14:replay:3") is None
    assert stream_projection.cursor_seq("conversation:conv_stream:seq:14") is None
    assert stream_projection.cursor_seq("conversation:conv_stream:seq:14:replay:3") is None
    assert stream_projection.cursor_seq("conversation:conv_stream:seq:14:replay:3:state:abc") == 14
    assert stream_projection.cursor_seq(14) is None
    assert stream_projection.cursor_seq(object()) is None
    assert (
        stream_projection.cursor_seq(
            "conversation:other_conv:seq:14:replay:3:state:abc",
            conversation_id="conv_stream",
        )
        is None
    )
    assert (
        stream_projection.cursor_seq(
            "conversation:conv_stream:seq:14:replay:3:state:abc",
            conversation_id="conv_stream",
        )
        == 14
    )
    assert stream_projection.cursor_seq("conversation:conv_stream:seq:14:replay:3:state:abc:complete") == 14
    assert stream_projection.cursor_seq(" 12 ") is None
    assert stream_projection.cursor_seq("not-a-cursor") is None


def test_conversation_stream_resume_cursor_validation_rejects_malformed_ids():
    with pytest.raises(HTTPException) as exc_info:
        conversation_streams._validate_conversation_stream_resume_cursor(
            "conversation:other_conv:seq:14:replay:3:state:abc",
            conversation_id="conv_stream",
        )

    assert exc_info.value.status_code == 400


async def test_conversation_stream_events_rejects_resume_seq_that_does_not_match_cursor():
    snapshot = {
        "conversation": {"metadata": {}},
        "is_active": False,
        "cursor": {"max_seq": 9},
    }

    with (
        patch.object(conversation_streams, "verify_conversation_access", new=AsyncMock(return_value=True)),
        patch.object(
            conversations.ConversationService,
            "list_runs",
            new=AsyncMock(return_value=[]),
        ),
        pytest.raises(HTTPException) as exc_info,
    ):
        async for _ in conversation_streams._conversation_stream_events(
            "conv_resume",
            canonical_test_user_id("auth0|user_test"),
            poll_interval=0,
            initial_snapshot=snapshot,
            resume_cursor="conversation:conv_resume:seq:4:replay:0:state:resume",
            resume_seq=5,
        ):
            pass

    assert exc_info.value.status_code == 400


async def test_conversation_stream_events_marks_snapshot_recovery_from_resume_cursor():
    snapshot = {
        "conversation": {"metadata": {}},
        "is_active": False,
        "cursor": {"max_seq": 9},
    }

    # No in-flight runs: the recovery stream resolves them to report
    # idle-watchdog presence, consistent with this non-active snapshot.
    with patch.object(
        conversations.ConversationService,
        "list_runs",
        new=AsyncMock(return_value=[]),
    ):
        events = [
            event
            async for event in conversation_streams._conversation_stream_events(
                "conv_resume",
                canonical_test_user_id("auth0|user_test"),
                poll_interval=0,
                initial_snapshot=snapshot,
                resume_cursor="conversation:conv_resume:seq:4:replay:0:state:resume",
            )
        ]

    assert [event["type"] for event in events] == ["conversation_snapshot", "conversation_stream_complete"]
    expected_snapshot_id = stream_projection.sse_id("conv_resume", {"max_seq": 9})
    assert events[0]["event_id"] == expected_snapshot_id
    assert events[0]["recovery"] == {
        "mode": "snapshot",
        "requested_cursor": "conversation:conv_resume:seq:4:replay:0:state:resume",
        "last_seen_seq": 4,
    }
    # Complete sentinel suffixes `:complete` so a reconnecting client's
    # `Last-Event-ID` distinguishes it from the snapshot at the same `seq`.
    assert events[1]["event_id"] == f"{expected_snapshot_id}:complete"


async def test_conversation_stream_recovery_reports_shared_watchdog_attachment():
    snapshot = {
        "conversation": {"metadata": {}},
        "is_active": False,
        "cursor": {"max_seq": 11},
    }
    runs = [
        _make_run(run_id="run_a", conversation_id="conv_resume", root_call_id="root-a"),
        _make_run(run_id="run_b", conversation_id="conv_resume", root_call_id="root-b"),
    ]

    async def _attach(root_call_id: str) -> str:
        return f"token-{root_call_id}"

    detach = AsyncMock(return_value=None)
    with (
        patch.object(conversations.ConversationService, "list_runs", new=AsyncMock(return_value=runs)),
        patch("agentflow_core.app.endpoints.detached_stream.detached_run_subscriber_attached", new=_attach),
        patch("agentflow_core.app.endpoints.conversation_streams.detached_run_subscriber_attached", new=_attach),
        patch("agentflow_core.app.endpoints.detached_stream.detached_run_subscriber_detached", new=detach),
        patch("agentflow_core.app.endpoints.conversation_streams.detached_run_subscriber_detached", new=detach),
    ):
        events = [
            event
            async for event in conversation_streams._conversation_stream_events(
                "conv_resume",
                canonical_test_user_id("auth0|user_test"),
                poll_interval=0,
                initial_snapshot=snapshot,
                resume_cursor="conversation:conv_resume:seq:4:replay:0:state:resume",
            )
        ]

    watchdog_recovery = events[0]["recovery"]["detached_run_watchdog"]
    assert watchdog_recovery == {
        "mode": "redis_shared_best_effort",
        "attached_root_call_ids": ["root-a", "root-b"],
        "failed_root_call_ids": [],
    }
    # Each id is detached with the exact token its attach returned.
    assert detach.await_args_list[0].args == ("root-a", "token-root-a")
    assert detach.await_args_list[1].args == ("root-b", "token-root-b")


async def test_conversation_stream_recovery_deduplicates_root_call_watchdog_attachment():
    snapshot = {
        "conversation": {"metadata": {}},
        "is_active": False,
        "cursor": {"max_seq": 11},
    }
    runs = [
        _make_run(run_id="run_first", conversation_id="conv_resume", root_call_id="root-shared"),
        _make_run(run_id="run_second", conversation_id="conv_resume", root_call_id="root-shared"),
    ]
    attach = AsyncMock(return_value="token-shared")
    detach = AsyncMock(return_value=None)

    with (
        patch.object(conversations.ConversationService, "list_runs", new=AsyncMock(return_value=runs)),
        patch("agentflow_core.app.endpoints.detached_stream.detached_run_subscriber_attached", new=attach),
        patch("agentflow_core.app.endpoints.conversation_streams.detached_run_subscriber_attached", new=attach),
        patch("agentflow_core.app.endpoints.detached_stream.detached_run_subscriber_detached", new=detach),
        patch("agentflow_core.app.endpoints.conversation_streams.detached_run_subscriber_detached", new=detach),
    ):
        events = [
            event
            async for event in conversation_streams._conversation_stream_events(
                "conv_resume",
                canonical_test_user_id("auth0|user_test"),
                poll_interval=0,
                initial_snapshot=snapshot,
                resume_cursor="conversation:conv_resume:seq:4:replay:0:state:resume",
            )
        ]

    watchdog_recovery = events[0]["recovery"]["detached_run_watchdog"]
    assert watchdog_recovery["attached_root_call_ids"] == ["root-shared"]
    attach.assert_awaited_once_with("root-shared")
    detach.assert_awaited_once_with("root-shared", "token-shared")


async def test_conversation_stream_recovery_does_not_detach_after_failed_attach():
    """A run whose attach raised must NOT be detached on close.

    The run row exists before its watchdog registers, so a recovery stream
    opening in that window can miss the attach. Detaching it anyway would
    decrement the ORIGINATING relay's subscriber count and re-arm the idle
    poll under a live subscriber. Only successfully-attached ids are detached.
    """
    snapshot = {
        "conversation": {"metadata": {}},
        "is_active": False,
        "cursor": {"max_seq": 11},
    }
    runs = [
        _make_run(run_id="run_broken", conversation_id="conv_resume", root_call_id="root-broken"),
        _make_run(run_id="run_ok", conversation_id="conv_resume", root_call_id="root-ok"),
    ]

    async def _attach(root_call_id: str) -> str:
        if root_call_id == "root-broken":
            raise RuntimeError("watchdog attach failed")
        return f"token-{root_call_id}"

    detach = AsyncMock(return_value=None)
    with (
        patch.object(conversations.ConversationService, "list_runs", new=AsyncMock(return_value=runs)),
        patch("agentflow_core.app.endpoints.detached_stream.detached_run_subscriber_attached", new=_attach),
        patch("agentflow_core.app.endpoints.conversation_streams.detached_run_subscriber_attached", new=_attach),
        patch("agentflow_core.app.endpoints.detached_stream.detached_run_subscriber_detached", new=detach),
        patch("agentflow_core.app.endpoints.conversation_streams.detached_run_subscriber_detached", new=detach),
    ):
        events = [
            event
            async for event in conversation_streams._conversation_stream_events(
                "conv_resume",
                canonical_test_user_id("auth0|user_test"),
                poll_interval=0,
                initial_snapshot=snapshot,
                resume_cursor="conversation:conv_resume:seq:4:replay:0:state:resume",
            )
        ]

    watchdog_recovery = events[0]["recovery"]["detached_run_watchdog"]
    assert watchdog_recovery == {
        "mode": "redis_shared_best_effort",
        "attached_root_call_ids": ["root-ok"],
        "failed_root_call_ids": ["root-broken"],
    }
    # Only the successfully-attached id is detached — the failed one is never
    # detached, so it cannot decrement another subscriber's presence.
    assert [call.args for call in detach.await_args_list] == [("root-ok", "token-root-ok")]


async def test_conversation_stream_recovery_detaches_all_watchdogs_after_cleanup_failure():
    snapshot = {
        "conversation": {"metadata": {}},
        "is_active": False,
        "cursor": {"max_seq": 11},
    }
    runs = [
        _make_run(run_id="run_first", conversation_id="conv_resume", root_call_id="root-first"),
        _make_run(run_id="run_second", conversation_id="conv_resume", root_call_id="root-second"),
    ]
    detach = AsyncMock(side_effect=[RuntimeError("detach failed"), None])

    async def _attach(root_call_id: str) -> str:
        return f"token-{root_call_id}"

    with (
        patch.object(conversations.ConversationService, "list_runs", new=AsyncMock(return_value=runs)),
        patch("agentflow_core.app.endpoints.detached_stream.detached_run_subscriber_attached", new=_attach),
        patch("agentflow_core.app.endpoints.conversation_streams.detached_run_subscriber_attached", new=_attach),
        patch("agentflow_core.app.endpoints.detached_stream.detached_run_subscriber_detached", new=detach),
        patch("agentflow_core.app.endpoints.conversation_streams.detached_run_subscriber_detached", new=detach),
    ):
        events = [
            event
            async for event in conversation_streams._conversation_stream_events(
                "conv_resume",
                canonical_test_user_id("auth0|user_test"),
                poll_interval=0,
                initial_snapshot=snapshot,
                resume_cursor="conversation:conv_resume:seq:4:replay:0:state:resume",
            )
        ]

    assert [event["type"] for event in events] == ["conversation_snapshot", "conversation_stream_complete"]
    assert [call.args for call in detach.await_args_list] == [
        ("root-first", "token-root-first"),
        ("root-second", "token-root-second"),
    ]


async def test_conversation_stream_recovery_ignores_malformed_root_call_ids():
    snapshot = {
        "conversation": {"metadata": {}},
        "is_active": False,
        "cursor": {"max_seq": 11},
    }
    runs = [
        _make_run(run_id="run_malformed", conversation_id="conv_resume", root_call_id=" root-trimmed "),
    ]
    attach = AsyncMock(return_value="token-trimmed")
    detach = AsyncMock(return_value=None)

    with (
        patch.object(conversations.ConversationService, "list_runs", new=AsyncMock(return_value=runs)),
        patch("agentflow_core.app.endpoints.detached_stream.detached_run_subscriber_attached", new=attach),
        patch("agentflow_core.app.endpoints.conversation_streams.detached_run_subscriber_attached", new=attach),
        patch("agentflow_core.app.endpoints.detached_stream.detached_run_subscriber_detached", new=detach),
        patch("agentflow_core.app.endpoints.conversation_streams.detached_run_subscriber_detached", new=detach),
    ):
        events = [
            event
            async for event in conversation_streams._conversation_stream_events(
                "conv_resume",
                canonical_test_user_id("auth0|user_test"),
                poll_interval=0,
                initial_snapshot=snapshot,
                resume_cursor="conversation:conv_resume:seq:4:replay:0:state:resume",
            )
        ]

    assert events[0]["recovery"] == {
        "mode": "snapshot",
        "requested_cursor": "conversation:conv_resume:seq:4:replay:0:state:resume",
        "last_seen_seq": 4,
    }
    attach.assert_not_awaited()
    detach.assert_not_awaited()


async def test_conversation_stream_stays_active_for_pending_tool_progress(
    monkeypatch,
):
    conv = _make_conversation(conversation_id="conv_stream_tool_progress")
    user_part = _make_part(
        part_id="p_user",
        conversation_id="conv_stream_tool_progress",
        part_type="user",
        seq=0,
        content="Run the export",
    )
    agent_part = _make_part(
        part_id="p_agent",
        conversation_id="conv_stream_tool_progress",
        part_type="agent_text",
        seq=1,
        content="Starting the export.",
        call_id="agent_root",
        status="completed",
        extra_metadata={"stream_state": "completed", "partial": False},
    )
    running_tool_first = _make_part(
        part_id="tool_call_1",
        conversation_id="conv_stream_tool_progress",
        part_type="tool_request",
        seq=2,
        call_id="tool_call_1",
        parent_call_id="agent_root",
        root_call_id="agent_root",
        tool_name="long_running_operation",
        status="running",
        input_data={"operation": "export"},
        display_metadata={"label": "Long Operation", "show_in_panel": True},
    )
    running_tool_first.output_data = {
        "type": "tool_result_delta",
        "result_type": "operation_transcript",
        "operation_id": "operation_1",
        "transcript_messages": [{"role": "assistant", "content": "Export started"}],
    }
    running_tool_second = _make_part(
        part_id="tool_call_1",
        conversation_id="conv_stream_tool_progress",
        part_type="tool_request",
        seq=2,
        call_id="tool_call_1",
        parent_call_id="agent_root",
        root_call_id="agent_root",
        tool_name="long_running_operation",
        status="running",
        input_data={"operation": "export"},
        display_metadata={"label": "Long Operation", "show_in_panel": True},
    )
    running_tool_second.output_data = {
        "type": "tool_result_delta",
        "result_type": "operation_transcript",
        "operation_id": "operation_1",
        "transcript_messages": [
            {"role": "assistant", "content": "Export started"},
            {"role": "assistant", "content": "Export is halfway done"},
        ],
    }
    completed_tool = _make_part(
        part_id="tool_call_1",
        conversation_id="conv_stream_tool_progress",
        part_type="tool_request",
        seq=2,
        call_id="tool_call_1",
        parent_call_id="agent_root",
        root_call_id="agent_root",
        tool_name="long_running_operation",
        status="completed",
        input_data={"operation": "export"},
        display_metadata={"label": "Long Operation", "show_in_panel": True},
    )
    tool_response = _make_part(
        part_id="tool_call_1__response",
        conversation_id="conv_stream_tool_progress",
        part_type="tool_response",
        seq=3,
        call_id="tool_call_1",
        parent_call_id="agent_root",
        root_call_id="agent_root",
        tool_name="long_running_operation",
        status="completed",
    )
    tool_response.output_data = {"status": "completed", "transcript": "Export completed"}

    part_snapshots = [
        [user_part, agent_part, running_tool_first],
        [user_part, agent_part, running_tool_second],
        [user_part, agent_part, completed_tool, tool_response],
    ]
    state = {"index": 0}

    async def fake_get_conversation_parts(*args, **kwargs):
        return part_snapshots[state["index"]]

    async def fake_list_runs(*args, **kwargs):
        return []

    async def advance_stream(_cursor, **_kwargs):
        state["index"] = min(state["index"] + 1, len(part_snapshots) - 1)

    async def fake_get_conversation_parts_stats(_conversation_id):
        parts = part_snapshots[state["index"]]
        pending_count = sum(1 for part in parts if stream_projection.is_pending_execution_part(part))
        return {
            "type_counts": {},
            "total": len(parts),
            "latest_time": max((part.started_at for part in parts if part.started_at), default=None),
            "max_seq": max((part.seq for part in parts), default=0),
            "streaming_text_count": sum(1 for part in parts if stream_projection.is_streaming_text_part(part)),
            "streaming_text_signature": stream_projection.streaming_text_signature(parts),
            "pending_collaboration": False,
            "pending_execution_count": pending_count,
            "pending_execution_signature": conversation_streams.pending_execution_signature(
                [part for part in parts if stream_projection.is_pending_execution_part(part)]
            ),
        }

    mock_db = AsyncMock()
    mock_db.get_conversation_metrics = AsyncMock(return_value=[])
    _mock_recovery_source(mock_db, monkeypatch)
    mock_db.get_conversation_attachments = AsyncMock(return_value=[])
    mock_db.has_pending_root_wake = AsyncMock(return_value=False)
    mock_db.get_conversation_stream_change_token = AsyncMock(
        side_effect=lambda _, **_kwargs: {"revision": state["index"]}
    )
    mock_db.get_conversation_parts_stats = fake_get_conversation_parts_stats

    with (
        patch.object(conversation_streams, "verify_conversation_access", new=AsyncMock(return_value=True)),
        patch.object(conversations.ConversationService, "get_conversation", new=AsyncMock(return_value=conv)),
        patch.object(conversations.ConversationService, "get_conversation_parts", new=fake_get_conversation_parts),
        patch.object(conversations.ConversationService, "list_runs", new=fake_list_runs),
        patch.object(conversations.ConversationService, "list_markers", new=AsyncMock(return_value=[])),
        patch.object(conversation_streams, "get_database", new=AsyncMock(return_value=mock_db)),
        patch.object(conversation_streams, "wait_for_conversation_stream_change", new=advance_stream),
    ):
        events = [
            event
            async for event in conversation_streams._conversation_stream_events(
                "conv_stream_tool_progress",
                canonical_test_user_id("auth0|user_test"),
                poll_interval=0.01,
            )
        ]

    assert [event["type"] for event in events] == [
        "conversation_snapshot",
        "conversation_update",
        "conversation_update",
        "conversation_stream_complete",
    ]
    live_deltas = [
        next(
            event
            for message in events[0]["content"]["messages"]
            for event in message.get("unifiedEvents", [])
            if event["type"] == "delta" and event["call_id"] == "tool_call_1"
        ),
        next(
            event
            for message in events[1]["content"]["delta"]["messages"]
            for event in message.get("unifiedEvents", [])
            if event["type"] == "delta" and event["call_id"] == "tool_call_1"
        ),
    ]
    assert live_deltas[0]["content"]["transcript_messages"][-1]["content"] == "Export started"
    assert live_deltas[1]["content"]["transcript_messages"][-1]["content"] == "Export is halfway done"
    assert events[0]["content"]["is_active"] is True
    assert events[1]["content"]["delta"]["is_active"] is True
    assert events[1]["content"]["delta"]["changed_parts"] == []
    assert events[2]["content"]["delta"]["is_active"] is False
    event_ids = [event["event_id"] for event in events]
    assert len(event_ids) == len(set(event_ids))


async def test_conversation_stream_events_detects_feedback_only_updates(
    monkeypatch,
):
    initial_updated_at = datetime(2026, 4, 24, 12, 0, tzinfo=timezone.utc)
    feedback_updated_at = datetime(2026, 4, 24, 12, 1, tzinfo=timezone.utc)
    final_updated_at = datetime(2026, 4, 24, 12, 2, tzinfo=timezone.utc)

    conv_initial = _make_conversation(conversation_id="conv_stream_feedback", replay_version=1)
    conv_initial.updated_at = initial_updated_at
    conv_feedback = _make_conversation(conversation_id="conv_stream_feedback", replay_version=2)
    conv_feedback.updated_at = feedback_updated_at
    conv_final = _make_conversation(conversation_id="conv_stream_feedback", replay_version=3)
    conv_final.updated_at = final_updated_at

    user_part = _make_part(
        part_id="p_user",
        conversation_id="conv_stream_feedback",
        part_type="user",
        seq=0,
        content="Hi",
    )
    initial_agent_part = _make_part(
        part_id="p_agent",
        conversation_id="conv_stream_feedback",
        part_type="agent_text",
        seq=1,
        content="Hello",
        status="streaming",
        extra_metadata={"stream_state": "streaming", "partial": True},
    )
    feedback_agent_part = _make_part(
        part_id="p_agent",
        conversation_id="conv_stream_feedback",
        part_type="agent_text",
        seq=1,
        content="Hello",
        status="streaming",
        extra_metadata={"stream_state": "streaming", "partial": True},
        feedback="thumbs_up",
        feedback_updated_at=feedback_updated_at,
    )
    final_agent_part = _make_part(
        part_id="p_agent",
        conversation_id="conv_stream_feedback",
        part_type="agent_text",
        seq=1,
        content="Hello",
        status="completed",
        extra_metadata={"stream_state": "completed", "partial": False},
        feedback="thumbs_up",
        feedback_updated_at=feedback_updated_at,
    )

    running_run = _make_run(conversation_id="conv_stream_feedback", status="running")
    final_run = _make_run(conversation_id="conv_stream_feedback", status="completed")
    conversation_snapshots = [conv_initial, conv_feedback, conv_final]
    part_snapshots = [
        [user_part, initial_agent_part],
        [user_part, feedback_agent_part],
        [user_part, final_agent_part],
    ]
    run_snapshots = [[running_run], [running_run], [final_run]]
    state = {"index": 0}

    async def fake_get_conversation(_conversation_id):
        return conversation_snapshots[state["index"]]

    async def fake_get_conversation_parts(*args, **kwargs):
        return part_snapshots[state["index"]]

    async def fake_list_runs(*args, **kwargs):
        status = kwargs.get("status")
        statuses = kwargs.get("statuses")
        runs = run_snapshots[state["index"]]
        if statuses is not None:
            return [run for run in runs if run.status in statuses]
        if status is None:
            return runs
        return [run for run in runs if run.status == status]

    async def advance_stream(_cursor, **_kwargs):
        state["index"] = min(state["index"] + 1, len(part_snapshots) - 1)

    async def fake_get_conversation_parts_stats(_conversation_id):
        parts = part_snapshots[state["index"]]
        return {
            "type_counts": {},
            "total": len(parts),
            "latest_time": max((part.started_at for part in parts if part.started_at), default=None),
            "max_seq": max((part.seq for part in parts), default=0),
            "streaming_text_count": sum(1 for part in parts if stream_projection.is_streaming_text_part(part)),
            "streaming_text_signature": stream_projection.streaming_text_signature(parts),
            "pending_collaboration": False,
        }

    mock_db = AsyncMock()
    mock_db.get_conversation_metrics = AsyncMock(return_value=[])
    _mock_recovery_source(mock_db, monkeypatch)
    mock_db.get_conversation_attachments = AsyncMock(return_value=[])
    mock_db.has_pending_root_wake = AsyncMock(return_value=False)
    mock_db.get_conversation_stream_change_token = AsyncMock(
        side_effect=lambda _, **_kwargs: {"revision": state["index"]}
    )
    mock_db.get_conversation_parts_stats = fake_get_conversation_parts_stats

    with (
        patch.object(conversation_streams, "verify_conversation_access", new=AsyncMock(return_value=True)),
        patch.object(conversations, "is_visible_feedback_assistant_part", new=AsyncMock(return_value=True)),
        patch.object(conversations.ConversationService, "get_conversation", new=fake_get_conversation),
        patch.object(conversations.ConversationService, "get_conversation_parts", new=fake_get_conversation_parts),
        patch.object(conversations.ConversationService, "list_runs", new=fake_list_runs),
        patch.object(conversations.ConversationService, "list_markers", new=AsyncMock(return_value=[])),
        patch.object(conversation_streams, "get_database", new=AsyncMock(return_value=mock_db)),
        patch.object(conversation_streams, "wait_for_conversation_stream_change", new=advance_stream),
    ):
        events = [
            event
            async for event in conversation_streams._conversation_stream_events(
                "conv_stream_feedback",
                canonical_test_user_id("auth0|user_test"),
                poll_interval=0.01,
            )
        ]

    assert [event["type"] for event in events] == [
        "conversation_snapshot",
        "conversation_update",
        "conversation_update",
        "conversation_stream_complete",
    ]
    feedback_values = [
        next(message for message in events[0]["content"]["messages"] if message["role"] == "assistant")["feedback"],
        next(message for message in events[1]["content"]["delta"]["messages"] if message["role"] == "assistant")[
            "feedback"
        ],
        next(message for message in events[2]["content"]["delta"]["messages"] if message["role"] == "assistant")[
            "feedback"
        ],
    ]
    assert feedback_values == [None, "thumbs_up", "thumbs_up"]
    assert events[1]["content"]["delta"]["changed_parts"][0]["id"] == "p_agent"
    assert events[1]["content"]["delta"]["changed_parts"][0]["feedback"] == "thumbs_up"
    assert "input_data" not in events[1]["content"]["delta"]["changed_parts"][0]
    assert "output_data" not in events[1]["content"]["delta"]["changed_parts"][0]
    assert "error_info" not in events[1]["content"]["delta"]["changed_parts"][0]
    assert [
        events[0]["content"]["cursor"]["conversation_replay_version"],
        events[1]["content"]["delta"]["cursor"]["conversation_replay_version"],
        events[2]["content"]["delta"]["cursor"]["conversation_replay_version"],
    ] == [1, 2, 3]
    event_ids = [event["event_id"] for event in events if event["type"] != "conversation_stream_complete"]
    assert event_ids[0].startswith("conversation:conv_stream_feedback:seq:1:replay:1:state:")
    assert event_ids[1].startswith("conversation:conv_stream_feedback:seq:1:replay:2:state:")
    assert event_ids[2].startswith("conversation:conv_stream_feedback:seq:1:replay:3:state:")
    assert len(event_ids) == len(set(event_ids))


async def test_stream_conversation_updates_uses_detached_sse_response():
    response = object()
    lease = Mock()
    create_sse_response_mock = Mock(return_value=response)

    async def fake_stream_events():
        if False:
            yield {}

    open_stream_mock = AsyncMock(return_value=fake_stream_events())

    with (
        patch.object(conversation_streams, "require_conversation_access", new=AsyncMock(return_value=None)),
        patch("agentflow_core.streaming.capacity.try_acquire_sse_slot", new=AsyncMock(return_value=lease)),
        patch.object(conversation_streams, "open_conversation_stream", new=open_stream_mock),
        patch.object(conversation_streams, "create_sse_response", new=create_sse_response_mock),
    ):
        actual = await conversation_streams.stream_conversation_updates(
            conversation_id="conv_stream_route",
            current_user=_test_user(),
            poll_interval=0.5,
            cursor="conversation:conv_stream_route:seq:3:replay:0:state:query",
            last_event_id="conversation:conv_stream_route:seq:2:replay:0:state:last",
        )

    assert actual is response
    open_stream_mock.assert_awaited_once_with(
        "conv_stream_route",
        canonical_test_user_id("auth0|user_test"),
        tenant_id="tenant-a",
        poll_interval=0.5,
        watch_goal=False,
        resume_cursor="conversation:conv_stream_route:seq:3:replay:0:state:query",
        resume_seq=3,
    )
    create_sse_response_mock.assert_called_once()
    assert create_sse_response_mock.call_args.kwargs["cancel_on_disconnect"] is False
    assert create_sse_response_mock.call_args.kwargs["sse_lease"] is lease


async def test_stream_conversation_updates_rejects_invalid_query_cursor_before_sse_handoff():
    open_stream_mock = AsyncMock()
    acquire_slot_mock = AsyncMock(return_value=True)

    with (
        patch.object(conversation_streams, "require_conversation_access", new=AsyncMock(return_value=None)),
        patch.object(conversation_streams, "open_conversation_stream", new=open_stream_mock),
        patch("agentflow_core.streaming.capacity.try_acquire_sse_slot", new=acquire_slot_mock),
        pytest.raises(HTTPException) as exc_info,
    ):
        await conversation_streams.stream_conversation_updates(
            conversation_id="conv_stream_route",
            current_user=_test_user(),
            poll_interval=0.5,
            cursor="conversation:other_route:seq:3:replay:0:state:query",
            last_event_id="conversation:conv_stream_route:seq:2:replay:0:state:last",
        )

    assert exc_info.value.status_code == 400
    open_stream_mock.assert_not_awaited()
    acquire_slot_mock.assert_not_awaited()


async def test_stream_conversation_updates_scopes_sse_slot_by_tenant_and_user():
    """Reconnect/refresh stream must pass tenant+user so the per-tenant and
    per-user distributed caps are enforced — not silently degraded to
    global-only acquisition."""
    captured: dict[str, str] = {}
    lease = Mock()

    async def _acquire(*, tenant_id: str, user_id: str):
        captured["tenant_id"] = tenant_id
        captured["user_id"] = user_id
        return lease

    async def fake_stream_events():
        if False:
            yield {}

    with (
        patch.object(conversation_streams, "require_conversation_access", new=AsyncMock(return_value=None)),
        patch("agentflow_core.streaming.capacity.try_acquire_sse_slot", new=_acquire),
        patch.object(
            conversation_streams, "open_conversation_stream", new=AsyncMock(return_value=fake_stream_events())
        ),
        patch.object(conversation_streams, "create_sse_response", new=Mock(return_value=object())),
    ):
        await conversation_streams.stream_conversation_updates(
            conversation_id="conv_stream_route",
            current_user=_test_user(),
            poll_interval=0.5,
        )

    assert captured == {"tenant_id": "tenant-a", "user_id": canonical_test_user_id("auth0|user_test")}


async def test_stream_conversation_updates_rejects_before_building_snapshot_when_sse_full():
    open_stream_mock = AsyncMock()

    with (
        patch.object(conversation_streams, "require_conversation_access", new=AsyncMock(return_value=None)),
        patch.object(conversation_streams, "open_conversation_stream", new=open_stream_mock),
        patch("agentflow_core.streaming.capacity.try_acquire_sse_slot", new=AsyncMock(return_value=None)),
        pytest.raises(HTTPException) as exc_info,
    ):
        await conversation_streams.stream_conversation_updates(
            conversation_id="conv_stream_route",
            current_user=_test_user(),
            poll_interval=0.5,
        )

    assert exc_info.value.status_code == 503
    open_stream_mock.assert_not_awaited()


async def test_open_conversation_stream_fails_before_streaming_when_conversation_is_missing():
    with (
        patch.object(conversations.ConversationService, "get_conversation", new=AsyncMock(return_value=None)),
        pytest.raises(HTTPException) as exc_info,
    ):
        await conversation_streams.open_conversation_stream(
            "conv_missing",
            canonical_test_user_id("auth0|user_test"),
            tenant_id="tenant-a",
            poll_interval=0.5,
            watch_goal=False,
            resume_cursor=None,
            resume_seq=None,
        )

    assert exc_info.value.status_code == 404


def test_update_conversation_part_feedback_rejects_unavailable_agent_lab_candidate():
    app = _build_test_app(_test_user)
    client = TestClient(app)
    candidate_conversation = _make_conversation(
        conversation_id="conv_feedback",
        origin_type="agent_lab",
        metadata={
            AGENT_LAB_METADATA_KEY: {
                AGENT_LAB_EXPERIMENT_ID_KEY: "lab_parent",
                AGENT_LAB_CANDIDATE_ID_KEY: "removed-agent",
            }
        },
    )
    session_conversation = _make_conversation(
        conversation_id="lab_parent",
        origin_type="agent_lab",
        metadata=_agent_lab_metadata(
            candidates=[
                {
                    "id": "removed-agent",
                    "kind": "agent",
                    "agent_id": "removed-agent",
                    "name": "RemovedAgent",
                    "display_name": "Removed target",
                    "conversation_id": "candidate-removed",
                }
            ],
        ),
    )
    mock_db = AsyncMock()

    with (
        patch.object(conversations, "is_visible_feedback_assistant_part", new=AsyncMock(return_value=True)),
        patch.object(conversation_views, "require_conversation_access", new=AsyncMock(return_value=None)),
        patch.object(
            conversations.ConversationService,
            "get_conversation",
            new=AsyncMock(side_effect=[candidate_conversation, session_conversation]),
        ),
        patch.object(conversations, "get_database", new=AsyncMock(return_value=mock_db)),
        patch.object(conversations, "ConversationPartStore", return_value=mock_db),
        patch(
            "agentflow_core.app.agent_lab_sessions.available_agent_lab_agent_ids",
            new=AsyncMock(return_value=set()),
        ),
        patch.object(
            conversations.ConversationService,
            "get_conversation_parts",
            new=AsyncMock(side_effect=AssertionError("read-only feedback must stop before loading parts")),
        ),
    ):
        response = client.patch(
            "/conversations/conv_feedback/parts/p_agent/feedback",
            json={"feedback": "thumbs_up"},
        )

    assert response.status_code == 409
    mock_db.update_conversation_part.assert_not_awaited()


def test_update_conversation_part_feedback_tenant_scope_skips_user_grants():
    app = _build_test_app(_test_admin_user)
    client = TestClient(app)

    agent_part = _make_part(part_id="p_agent", part_type="agent_text", seq=1, content="Hello")
    updated_part = _make_part(
        part_id="p_agent",
        part_type="agent_text",
        seq=1,
        content="Hello",
        feedback="thumbs_up",
        feedback_updated_at=datetime(2026, 4, 24, 12, 0, tzinfo=timezone.utc),
    )
    mock_db = AsyncMock()
    mock_db.update_conversation_part = AsyncMock(return_value=updated_part)
    tenant_guard = AsyncMock(return_value=True)
    visible_guard = AsyncMock(side_effect=AssertionError("tenant writes must not use user grants"))

    with (
        patch.object(conversations, "is_visible_feedback_assistant_part", new=AsyncMock(return_value=True)),
        patch.object(conversations, "is_tenant_admin_principal", new=tenant_guard),
        patch.object(conversation_views, "require_conversation_access", new=visible_guard),
        patch.object(
            conversations.ConversationService,
            "get_conversation",
            new=AsyncMock(return_value=_make_conversation(conversation_id="conv_feedback")),
        ),
        patch.object(
            conversations.ConversationService,
            "get_conversation_part",
            new=AsyncMock(return_value=agent_part),
        ),
        patch.object(conversations, "get_database", new=AsyncMock(return_value=mock_db)),
        patch.object(conversations, "ConversationPartStore", return_value=mock_db),
    ):
        response = client.patch(
            "/conversations/conv_feedback/parts/p_agent/feedback",
            params={"scope": "tenant"},
            json={"feedback": "thumbs_up"},
        )

    assert response.status_code == 200
    assert response.json()["feedback"] == "thumbs_up"
    tenant_guard.assert_awaited_once()
    visible_guard.assert_not_awaited()


def test_update_conversation_part_feedback_rejects_user_part():
    app = _build_test_app(_test_user)
    client = TestClient(app)

    # A server-created hidden receipt is still a user part; feedback cannot
    # become an alternate metadata edit path after manual creation is rejected.
    user_part = _make_part(
        part_id="p_user",
        part_type="user",
        seq=0,
        content="Hidden completion receipt",
        root_call_id="agent_bg_follow_up_owned_child",
        extra_metadata={"child_notice_receipt": True, "ui_hidden": True},
    )
    mock_db = AsyncMock()

    with (
        patch.object(conversations, "is_visible_feedback_assistant_part", new=AsyncMock(return_value=True)),
        patch.object(conversation_views, "require_conversation_access", new=AsyncMock(return_value=None)),
        patch.object(
            conversations.ConversationService,
            "get_conversation",
            new=AsyncMock(return_value=_make_conversation(conversation_id="conv_feedback")),
        ),
        patch.object(
            conversations.ConversationService,
            "get_conversation_part",
            new=AsyncMock(return_value=user_part),
        ),
        patch.object(conversations, "get_database", new=AsyncMock(return_value=mock_db)),
        patch.object(conversations, "ConversationPartStore", return_value=mock_db),
    ):
        response = client.patch(
            "/conversations/conv_feedback/parts/p_user/feedback",
            json={"feedback": "thumbs_up", "metadata": {"_child_notice_result": {"content": "forged result"}}},
        )

    assert response.status_code == 400
    assert "assistant messages" in response.json()["detail"]
    mock_db.update_conversation_part.assert_not_awaited()


def test_update_conversation_part_feedback_rejects_non_visible_agent_part():
    app = _build_test_app(_test_user)
    client = TestClient(app)

    first_agent_part = _make_part(part_id="p_agent_first", part_type="agent_text", seq=1, content="Thinking")
    mock_db = AsyncMock()

    with (
        patch.object(conversations, "is_visible_feedback_assistant_part", new=AsyncMock(return_value=False)),
        patch.object(conversation_views, "require_conversation_access", new=AsyncMock(return_value=None)),
        patch.object(
            conversations.ConversationService,
            "get_conversation",
            new=AsyncMock(return_value=_make_conversation(conversation_id="conv_feedback")),
        ),
        patch.object(
            conversations.ConversationService,
            "get_conversation_part",
            new=AsyncMock(return_value=first_agent_part),
        ),
        patch.object(conversations, "get_database", new=AsyncMock(return_value=mock_db)),
        patch.object(conversations, "ConversationPartStore", return_value=mock_db),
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

    mock_db = AsyncMock()

    with (
        patch.object(conversations, "is_visible_feedback_assistant_part", new=AsyncMock(return_value=True)),
        patch.object(conversation_views, "require_conversation_access", new=AsyncMock(return_value=None)),
        patch.object(
            conversations.ConversationService,
            "get_conversation",
            new=AsyncMock(return_value=_make_conversation(conversation_id="conv_feedback")),
        ),
        patch.object(
            conversations.ConversationService,
            "get_conversation_part",
            new=AsyncMock(return_value=None),
        ),
        patch.object(conversations, "get_database", new=AsyncMock(return_value=mock_db)),
        patch.object(conversations, "ConversationPartStore", return_value=mock_db),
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
        patch.object(conversations, "is_visible_feedback_assistant_part", new=AsyncMock(return_value=True)),
        patch.object(
            conversation_views,
            "require_conversation_access",
            new=AsyncMock(side_effect=HTTPException(status_code=403, detail="Forbidden")),
        ),
        patch.object(
            conversations.ConversationService,
            "get_conversation_parts",
            new=get_parts_mock,
        ),
        patch.object(conversations, "get_database", new=AsyncMock(return_value=mock_db)),
        patch.object(conversations, "ConversationPartStore", return_value=mock_db),
    ):
        response = client.patch(
            "/conversations/conv_feedback/parts/p_agent/feedback",
            json={"feedback": "thumbs_up"},
        )

    assert response.status_code == 403
    get_parts_mock.assert_not_awaited()
    mock_db.update_conversation_part.assert_not_awaited()


def test_update_conversation_part_feedback_requires_feedback_field():
    app = _build_test_app(_test_user)
    client = TestClient(app)

    response = client.patch(
        "/conversations/conv_feedback/parts/p_agent/feedback",
        json={},
    )

    assert response.status_code == 422


def test_delete_conversation_messages_from_part_cascades_from_user_message():
    app = _build_test_app(_test_user)
    client = TestClient(app)

    parts = [
        _make_part(part_id="p_user_1", conversation_id="conv_delete", part_type="user", seq=0, content="First"),
        _make_part(
            part_id="p_assistant_1",
            conversation_id="conv_delete",
            part_type="agent_text",
            seq=1,
            content="First answer",
        ),
        _make_part(part_id="p_user_2", conversation_id="conv_delete", part_type="user", seq=2, content="Second"),
    ]

    with (
        patch.object(
            conversations, "try_acquire_request_lock", new=AsyncMock(return_value=SimpleNamespace(release=AsyncMock()))
        ),
        patch.object(
            conversation_views,
            "require_conversation_access",
            new=AsyncMock(return_value=None),
        ) as require_access_mock,
        patch.object(
            conversations.ConversationService,
            "get_conversation_part",
            new=AsyncMock(return_value=parts[-1]),
        ),
        patch.object(
            conversations,
            "cancel_active_runs_for_conversation",
            new=AsyncMock(return_value=["run_1"]),
        ) as cancel_runs_mock,
        patch.object(
            root_turn,
            "truncate_from_user_part",
            new=AsyncMock(return_value=(2, True)),
        ) as mark_replaced_mock,
        patch.object(
            conversations.ConversationService,
            "get_conversation",
            new=AsyncMock(
                return_value=SimpleNamespace(
                    metadata={"llm_memory_checkpoint": {"covered_until_seq": 2}},
                )
            ),
        ),
        patch.object(
            conversations.ConversationService,
            "invalidate_memory_checkpoint",
            new=AsyncMock(),
        ) as invalidate_checkpoint_mock,
    ):
        response = client.delete("/conversations/conv_delete/parts/p_user_2")

    assert response.status_code == 204
    require_access_mock.assert_awaited_once_with(
        "conv_delete",
        canonical_test_user_id("auth0|user_test"),
        required_access_level="editor",
    )
    cancel_runs_mock.assert_awaited_once_with(
        "conv_delete",
        tenant="tenant-a",
        user_id=canonical_test_user_id("auth0|user_test"),
        require_settled=True,
    )
    mark_replaced_mock.assert_awaited_once_with("conv_delete", "p_user_2")
    invalidate_checkpoint_mock.assert_not_awaited()  # The shared service owns checkpoint invalidation.


def test_delete_conversation_messages_preserves_parts_when_cancellation_is_unconfirmed():
    client = TestClient(_build_test_app(_test_user))
    part = _make_part(part_id="p_user", conversation_id="conv_delete", part_type="user", seq=0, content="Question")
    with (
        patch.object(
            conversations, "try_acquire_request_lock", new=AsyncMock(return_value=SimpleNamespace(release=AsyncMock()))
        ),
        patch.object(conversation_views, "require_conversation_access", new=AsyncMock(return_value=None)),
        patch.object(
            conversations.ConversationService,
            "get_conversation",
            new=AsyncMock(return_value=_make_conversation(conversation_id="conv_delete")),
        ),
        patch.object(conversations.ConversationService, "get_conversation_part", new=AsyncMock(return_value=part)),
        patch.object(
            conversations,
            "cancel_active_runs_for_conversation",
            new=AsyncMock(
                side_effect=HTTPException(status_code=409, detail="Previous turn cancellation is not confirmed."),
            ),
        ),
        patch.object(root_turn, "truncate_from_user_part", new=AsyncMock()) as replace,
    ):
        response = client.delete("/conversations/conv_delete/parts/p_user")
    assert response.status_code == 409
    replace.assert_not_awaited()


def test_delete_conversation_messages_from_part_rejects_non_user_part():
    app = _build_test_app(_test_user)
    client = TestClient(app)
    non_user_part = _make_part(
        part_id="p_assistant",
        conversation_id="conv_delete",
        part_type="agent_text",
        seq=1,
        content="Assistant",
    )

    with (
        patch.object(
            conversations, "try_acquire_request_lock", new=AsyncMock(return_value=SimpleNamespace(release=AsyncMock()))
        ),
        patch.object(conversation_views, "require_conversation_access", new=AsyncMock(return_value=None)),
        patch.object(
            conversations.ConversationService,
            "get_conversation",
            new=AsyncMock(return_value=_make_conversation(conversation_id="conv_delete")),
        ),
        patch.object(
            conversations.ConversationService,
            "get_conversation_part",
            new=AsyncMock(return_value=non_user_part),
        ),
        patch.object(
            conversations.ConversationService,
            "mark_parts_replaced_from_seq",
            new=AsyncMock(),
        ) as mark_replaced_mock,
    ):
        response = client.delete("/conversations/conv_delete/parts/p_assistant")

    assert response.status_code == 404
    mark_replaced_mock.assert_not_awaited()


def test_delete_conversation_messages_from_part_reports_concurrent_replacement():
    app = _build_test_app(_test_user)
    client = TestClient(app)
    user_part = _make_part(
        part_id="p_user",
        conversation_id="conv_delete",
        part_type="user",
        seq=1,
        content="User",
    )

    with (
        patch.object(
            conversations, "try_acquire_request_lock", new=AsyncMock(return_value=SimpleNamespace(release=AsyncMock()))
        ),
        patch.object(conversation_views, "require_conversation_access", new=AsyncMock(return_value=None)),
        patch.object(
            conversations.ConversationService,
            "get_conversation",
            new=AsyncMock(return_value=_make_conversation(conversation_id="conv_delete")),
        ),
        patch.object(
            conversations.ConversationService,
            "get_conversation_part",
            new=AsyncMock(return_value=user_part),
        ),
        patch.object(conversations, "cancel_active_runs_for_conversation", new=AsyncMock(return_value=[])),
        patch.object(
            root_turn,
            "truncate_from_user_part",
            new=AsyncMock(return_value=(0, False)),
        ),
    ):
        response = client.delete("/conversations/conv_delete/parts/p_user")

    assert response.status_code == 409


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
        patch.object(conversations.ConversationService, "get_conversation", new=AsyncMock(return_value=None)),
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
            "get_conversation",
            new=AsyncMock(return_value=_make_conversation(conversation_id="conv_valid")),
        ),
        patch.object(
            conversations.ConversationService,
            "delete_conversation",
            new=AsyncMock(return_value=True),
        ),
    ):
        response = client.delete("/conversations/conv_valid")

    assert response.status_code == 204
    assert response.content == b""


def test_update_conversation_changes_title():
    app = _build_test_app(_test_user)
    client = TestClient(app)

    updated = _make_conversation(conversation_id="conv_upd", title="New Title")

    with (
        patch.object(
            conversation_views,
            "require_conversation_access",
            new=AsyncMock(return_value=None),
        ),
        patch.object(
            conversations.ConversationService,
            "get_conversation",
            new=AsyncMock(side_effect=[_make_conversation(conversation_id="conv_upd"), updated]),
        ) as get_mock,
        patch.object(conversations.ConversationService, "update_conversation", new=AsyncMock()) as update_mock,
    ):
        response = client.patch("/conversations/conv_upd", json={"title": "New Title"})

    assert response.status_code == 200
    body = response.json()
    assert body["id"] == "conv_upd"
    assert body["title"] == "New Title"
    assert body["agent_id"] == updated.agent_id
    update_mock.assert_awaited_once_with(
        "conv_upd", title="New Title", archived=None, metadata=None, return_updated=False
    )
    assert get_mock.await_args_list[-1].kwargs == {"user_id": _test_user().user_id}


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
            conversation_inspection,
            "require_conversation_access",
            new=AsyncMock(return_value=None),
        ),
        patch.object(
            conversations.ConversationService,
            "get_conversation_parts",
            new=AsyncMock(return_value=[user_part, agent_part]),
        ),
        patch.object(
            conversation_inspection.history_rebuilder,
            "rebuild",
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


@pytest.mark.parametrize("scope", ["visible", "tenant"])
def test_get_conversation_info_returns_admin_summary(scope):
    app = _build_test_app(_test_admin_user)
    client = TestClient(app)
    exact_cost = Decimal("0.1234567891234567890123456789")
    info = ConversationInfo(
        conversation_id="conv_info",
        owner_user_id=canonical_test_user_id("auth0|owner"),
        total_cost_usd=exact_cost,
        message_count=14,
        tool_call_count=9,
        artifact_count=3,
        duration_seconds=1122,
    )

    with (
        patch.object(conversations, "require_conversation_access", new=AsyncMock(return_value=None)) as access_mock,
        patch.object(conversations, "get_conversation_info", new=AsyncMock(return_value=info)) as info_mock,
    ):
        response = client.get("/conversations/conv_info/info", params={"scope": scope})

    assert response.status_code == 200
    assert response.json() == {
        "conversation_id": "conv_info",
        "owner_user_id": canonical_test_user_id("auth0|owner"),
        "total_cost_usd": str(exact_cost),
        "message_count": 14,
        "tool_call_count": 9,
        "artifact_count": 3,
        "duration_seconds": 1122,
    }
    assert f'"total_cost_usd":"{exact_cost}"' in response.text
    if scope == "visible":
        access_mock.assert_awaited_once_with("conv_info", _test_admin_user().user_id)
    else:
        access_mock.assert_not_awaited()
    info_mock.assert_awaited_once_with("conv_info")


@pytest.mark.parametrize("scope", ["visible", "tenant"])
def test_get_conversation_info_requires_tenant_admin(scope):
    app = _build_test_app(_test_plain_user)
    client = TestClient(app)

    with (
        patch.object(
            conversations,
            "require_tenant_admin_principal",
            new=AsyncMock(side_effect=HTTPException(status_code=403, detail="Tenant admin permission required")),
        ),
        patch.object(conversations, "get_conversation_info", new=AsyncMock()) as info_mock,
    ):
        response = client.get("/conversations/conv_info/info", params={"scope": scope})

    assert response.status_code == 403
    info_mock.assert_not_awaited()


def test_get_conversation_llm_format_requires_debug_scope_before_loading_parts():
    app = _build_test_app(_test_plain_user)
    client = TestClient(app)

    with patch.object(
        conversations.ConversationService,
        "get_conversation_parts",
        new=AsyncMock(),
    ) as mock_parts:
        response = client.get("/conversations/conv_llm/llm-format")

    assert response.status_code == 403
    assert "agentflow:conversations:debug" in response.json()["detail"]
    mock_parts.assert_not_awaited()


def test_get_conversation_llm_format_accepts_debug_scoped_machine_without_base_scope():
    app = _build_test_app(_test_machine_with_conversation_debug_scope)
    client = TestClient(app)

    with (
        patch.object(
            conversation_inspection, "require_conversation_access", new=AsyncMock(return_value=None)
        ) as access_mock,
        patch.object(conversations.ConversationService, "get_conversation_parts", new=AsyncMock(return_value=[])),
        patch.object(conversation_inspection.history_rebuilder, "rebuild", new=AsyncMock(return_value=[])),
    ):
        response = client.get("/conversations/conv_llm/llm-format")

    assert response.status_code == 200
    access_mock.assert_awaited_once_with("conv_llm", _test_machine_with_conversation_debug_scope().user_id)


def test_get_conversation_context_usage_detail_returns_metric_snapshot():
    app = _build_test_app(_test_user)
    client = TestClient(app)

    metric = _make_metric(
        call_id="call_context",
        custom_metrics={
            "primary_input_tokens": 79_000,
            "primary_context_window_size": 200_000,
            CONTEXT_USAGE_SUMMARY_METRIC_KEY: {
                "version": 1,
                "context_window_tokens": 200_000,
                "detail_available": True,
                "categories": [{"id": "instructions", "label": "System instructions", "tokens": 3400, "item_count": 1}],
            },
            CONTEXT_USAGE_DETAIL_METRIC_KEY: {
                "version": 1,
                "model": "openai/gpt-5.4",
                "categories": [
                    {
                        "id": "instructions",
                        "label": "System instructions",
                        "tokens": 3400,
                        "items": [
                            {
                                "id": "instructions-1",
                                "label": "System instructions 1",
                                "source_type": "system_message",
                                "tokens": 3400,
                                "content": "Follow the system prompt.",
                                "metadata": {},
                                "render_order": 0,
                            }
                        ],
                    }
                ],
            },
        },
    )
    mock_db = AsyncMock()
    mock_db.get_execution_metrics = AsyncMock(return_value=[metric])

    with (
        patch.object(
            conversation_inspection, "require_conversation_access", new=AsyncMock(return_value=None)
        ) as access_mock,
        patch.object(
            conversations.ConversationService,
            "get_conversation",
            new=AsyncMock(
                return_value=_make_conversation(
                    origin_type="agent_lab",
                    metadata={
                        AGENT_LAB_METADATA_KEY: {
                            AGENT_LAB_EXPERIMENT_ID_KEY: "conv_parent",
                            AGENT_LAB_CANDIDATE_ID_KEY: "candidate-main",
                        }
                    },
                )
            ),
        ) as get_conversation_mock,
        patch.object(conversation_inspection, "ExecutionMetricStore", side_effect=lambda owner: owner),
        patch.object(conversation_inspection, "get_database", new=AsyncMock(return_value=mock_db)),
    ):
        response = client.get("/conversations/conv_1/context-usage/call_context")

    assert response.status_code == 200
    access_mock.assert_awaited_once_with("conv_1", canonical_test_user_id("auth0|user_test"))
    get_conversation_mock.assert_awaited_once_with("conv_1")
    mock_db.get_execution_metrics.assert_awaited_once_with("call_context")
    body = response.json()
    assert body["source"] == "execution_metrics.custom_metrics"
    assert body["summary"]["input_tokens"] == 79_000
    assert body["summary"]["usage_ratio"] == 79_000 / 200_000
    assert body["summary"]["categories"][0]["tokens"] == 79_000
    assert body["detail"]["categories"][0]["tokens"] == 79_000
    assert body["detail"]["categories"][0]["items"][0]["tokens"] == 79_000
    assert body["detail"]["categories"][0]["items"][0]["content"] == "Follow the system prompt."
    assert body["detail"]["ordered_items"][0]["id"] == "instructions-1"
    assert body["detail"]["ordered_items"][0]["render_order"] == 0


def test_get_conversation_context_usage_detail_returns_debug_captured_regular_chat_snapshot():
    app = _build_test_app(_test_user)
    client = TestClient(app)
    metric = _make_metric(
        call_id="call_debug_context",
        custom_metrics={
            DEBUG_CAPTURE_METRIC_KEY: True,
            "primary_input_tokens": 3400,
            "primary_context_window_size": 200_000,
            CONTEXT_USAGE_SUMMARY_METRIC_KEY: {
                "version": 1,
                "context_window_tokens": 200_000,
                "detail_available": True,
                "categories": [{"id": "instructions", "label": "System instructions", "tokens": 3400, "item_count": 1}],
            },
            CONTEXT_USAGE_DETAIL_METRIC_KEY: {
                "version": 1,
                "model": "openai/gpt-5.4",
                "categories": [
                    {
                        "id": "instructions",
                        "label": "System instructions",
                        "tokens": 3400,
                        "items": [
                            {
                                "id": "instructions-1",
                                "label": "System instructions 1",
                                "source_type": "system_message",
                                "tokens": 3400,
                                "content": "Follow the system prompt.",
                                "metadata": {},
                                "render_order": 0,
                            }
                        ],
                    }
                ],
            },
        },
    )
    mock_db = AsyncMock()
    mock_db.get_execution_metrics = AsyncMock(return_value=[metric])

    with (
        patch.object(conversation_inspection, "require_conversation_access", new=AsyncMock(return_value=None)),
        patch.object(
            conversations.ConversationService,
            "get_conversation",
            new=AsyncMock(return_value=_make_conversation(origin_type="user_chat")),
        ),
        patch.object(conversation_inspection, "ExecutionMetricStore", side_effect=lambda owner: owner),
        patch.object(conversation_inspection, "get_database", new=AsyncMock(return_value=mock_db)),
    ):
        response = client.get("/conversations/conv_1/context-usage/call_debug_context")

    assert response.status_code == 200
    assert response.json()["call_id"] == "call_debug_context"
    assert response.json()["detail"]["ordered_items"][0]["content"] == "Follow the system prompt."


def test_get_conversation_context_usage_detail_requires_conversation_scope_before_loading_metrics():
    app = _build_test_app(_test_machine_without_conversation_scope)
    client = TestClient(app)
    mock_db = AsyncMock()
    mock_db.get_execution_metrics = AsyncMock()

    with (
        patch.object(conversation_inspection, "require_conversation_access", new=AsyncMock()) as access_mock,
        patch.object(conversations.ConversationService, "get_conversation", new=AsyncMock()) as get_conversation_mock,
        patch.object(conversation_inspection, "ExecutionMetricStore", side_effect=lambda owner: owner),
        patch.object(conversation_inspection, "get_database", new=AsyncMock(return_value=mock_db)),
    ):
        response = client.get("/conversations/conv_1/context-usage/call_context")

    assert response.status_code == 403
    assert "agentflow:conversations" in response.json()["detail"]
    access_mock.assert_not_awaited()
    get_conversation_mock.assert_not_awaited()
    mock_db.get_execution_metrics.assert_not_awaited()


def test_get_conversation_context_usage_detail_requires_conversation_access_before_loading_metrics():
    app = _build_test_app(_test_user)
    client = TestClient(app)
    mock_db = AsyncMock()
    mock_db.get_execution_metrics = AsyncMock()
    access_denied = HTTPException(status_code=403, detail="denied")

    with (
        patch.object(
            conversation_inspection, "require_conversation_access", new=AsyncMock(side_effect=access_denied)
        ) as access_mock,
        patch.object(conversations.ConversationService, "get_conversation", new=AsyncMock()) as get_conversation_mock,
        patch.object(conversation_inspection, "ExecutionMetricStore", side_effect=lambda owner: owner),
        patch.object(conversation_inspection, "get_database", new=AsyncMock(return_value=mock_db)),
    ):
        response = client.get("/conversations/conv_1/context-usage/call_context")

    assert response.status_code == 403
    assert response.json()["detail"] == "denied"
    access_mock.assert_awaited_once_with("conv_1", canonical_test_user_id("auth0|user_test"))
    get_conversation_mock.assert_not_awaited()
    mock_db.get_execution_metrics.assert_not_awaited()


def test_get_conversation_context_usage_detail_requires_debug_capture_for_regular_conversation():
    app = _build_test_app(_test_user)
    client = TestClient(app)
    mock_db = AsyncMock()
    mock_db.get_execution_metrics = AsyncMock(return_value=[_make_metric(call_id="call_context")])

    with (
        patch.object(
            conversation_inspection, "require_conversation_access", new=AsyncMock(return_value=None)
        ) as access_mock,
        patch.object(
            conversations.ConversationService,
            "get_conversation",
            new=AsyncMock(return_value=_make_conversation(origin_type="user_chat")),
        ) as get_conversation_mock,
        patch.object(conversation_inspection, "ExecutionMetricStore", side_effect=lambda owner: owner),
        patch.object(conversation_inspection, "get_database", new=AsyncMock(return_value=mock_db)),
    ):
        response = client.get("/conversations/conv_1/context-usage/call_context")

    assert response.status_code == 404
    assert "not captured in debug mode" in response.json()["detail"]
    access_mock.assert_awaited_once_with("conv_1", canonical_test_user_id("auth0|user_test"))
    get_conversation_mock.assert_awaited_once_with("conv_1")
    mock_db.get_execution_metrics.assert_awaited_once_with("call_context")


def test_get_conversation_context_usage_detail_rejects_agent_lab_session_before_loading_metrics():
    app = _build_test_app(_test_user)
    client = TestClient(app)
    mock_db = AsyncMock()
    mock_db.get_execution_metrics = AsyncMock()

    with (
        patch.object(
            conversation_inspection, "require_conversation_access", new=AsyncMock(return_value=None)
        ) as access_mock,
        patch.object(
            conversations.ConversationService,
            "get_conversation",
            new=AsyncMock(
                return_value=_make_conversation(
                    origin_type="agent_lab",
                    metadata=_agent_lab_metadata(candidates=[]),
                )
            ),
        ) as get_conversation_mock,
        patch.object(conversation_inspection, "ExecutionMetricStore", side_effect=lambda owner: owner),
        patch.object(conversation_inspection, "get_database", new=AsyncMock(return_value=mock_db)),
    ):
        response = client.get("/conversations/conv_session/context-usage/call_context")

    assert response.status_code == 404
    assert "not an Agent Lab candidate conversation" in response.json()["detail"]
    access_mock.assert_awaited_once_with("conv_session", canonical_test_user_id("auth0|user_test"))
    get_conversation_mock.assert_awaited_once_with("conv_session")
    mock_db.get_execution_metrics.assert_not_awaited()


def test_unauthorized_access_returns_401():
    """Unauthenticated requests are rejected."""

    def _unauthorized():
        raise HTTPException(status_code=401, detail="Unauthorized")

    app = _build_test_app(_unauthorized)
    client = TestClient(app)

    with patch.object(
        conversations.ConversationService,
        "list_conversation_page",
        new=AsyncMock(),
    ) as mock_list:
        response = client.get("/conversations")

    assert response.status_code == 401
    mock_list.assert_not_awaited()


def test_conversation_access_denied_returns_404():
    """The timeline hides conversations without an active matching grant."""
    app = _build_test_app(_test_user)
    client = TestClient(app)

    mock_db = AsyncMock()
    mock_db.get_conversation_timeline_data.return_value = None
    with patch.object(
        conversations,
        "get_database",
        new=AsyncMock(return_value=mock_db),
    ):
        response = client.get("/conversations/conv_other_user/timeline")

    assert response.status_code == 404
    assert response.json() == {"detail": "Conversation not found"}
    assert mock_db.get_conversation_timeline_data.await_args.kwargs["require_user_grant"] is True


def test_update_conversation_rejects_empty_updates():
    app = _build_test_app(_test_user)
    client = TestClient(app)

    with patch.object(
        conversation_views,
        "require_conversation_access",
        new=AsyncMock(return_value=None),
    ):
        response = client.patch("/conversations/conv_upd", json={})

    # Pydantic's model_validator rejects bodies that supply no actionable field
    # (FastAPI surfaces ValidationError as 422 by default).
    assert response.status_code == 422
    detail = response.json()["detail"]
    assert any("At least one of" in str(err.get("msg", "")) for err in detail)


def test_update_conversation_rejects_all_none_updates():
    app = _build_test_app(_test_user)
    client = TestClient(app)

    with patch.object(
        conversation_views,
        "require_conversation_access",
        new=AsyncMock(return_value=None),
    ):
        response = client.patch(
            "/conversations/conv_upd",
            json={"title": None, "is_active": None, "metadata": None},
        )

    # Supplying every field as null is the same observable intent as an empty
    # body — neither carries an actionable update.
    assert response.status_code == 422
    detail = response.json()["detail"]
    assert any("At least one of" in str(err.get("msg", "")) for err in detail)


def test_update_conversation_rejects_extra_fields():
    app = _build_test_app(_test_user)
    client = TestClient(app)

    with patch.object(
        conversation_views,
        "require_conversation_access",
        new=AsyncMock(return_value=None),
    ):
        response = client.patch(
            "/conversations/conv_upd",
            json={"title": "New Title", "unexpected_field": True},
        )

    assert response.status_code == 422


def test_update_conversation_rejects_agent_lab_metadata_keys():
    app = _build_test_app(_test_user)
    client = TestClient(app)

    response = client.patch(
        "/conversations/conv_upd",
        json={"metadata": _agent_lab_metadata(candidates=[])},
    )

    assert response.status_code == 422
    assert "Agent Lab metadata keys are reserved" in str(response.json()["detail"])


def test_update_conversation_rejects_runtime_model_state_metadata_keys():
    """Fails when a client can overwrite runtime model state such as the tool-result eviction watermark."""
    app = _build_test_app(_test_user)
    client = TestClient(app)

    response = client.patch(
        "/conversations/conv_upd",
        json={"metadata": {"llm_tool_result_evicted_through_seq": 0}},
    )

    assert response.status_code == 422
    assert "'llm_' metadata keys hold runtime model state" in str(response.json()["detail"])


def test_update_conversation_rejects_agent_lab_origin_type():
    app = _build_test_app(_test_user)
    client = TestClient(app)

    response = client.patch("/conversations/conv_upd", json={"title": "New Title", "origin_type": "agent_lab"})

    assert response.status_code == 422
    assert "reserved for Agent Lab endpoints" in str(response.json()["detail"])


def test_update_conversation_rejects_blank_title():
    app = _build_test_app(_test_user)
    client = TestClient(app)

    with patch.object(
        conversation_views,
        "require_conversation_access",
        new=AsyncMock(return_value=None),
    ):
        response = client.patch("/conversations/conv_upd", json={"title": "   "})

    assert response.status_code == 422


def test_update_conversation_strips_title_whitespace():
    app = _build_test_app(_test_user)
    client = TestClient(app)

    updated = _make_conversation(conversation_id="conv_upd", title="Trimmed Title")

    with (
        patch.object(
            conversation_views,
            "require_conversation_access",
            new=AsyncMock(return_value=None),
        ),
        patch.object(
            conversations.ConversationService,
            "get_conversation",
            new=AsyncMock(side_effect=[_make_conversation(conversation_id="conv_upd"), updated]),
        ),
        patch.object(conversations.ConversationService, "update_conversation", new=AsyncMock()) as update_mock,
    ):
        response = client.patch(
            "/conversations/conv_upd",
            json={"title": "  Trimmed Title  "},
        )

    assert response.status_code == 200
    assert response.json()["title"] == "Trimmed Title"
    update_mock.assert_awaited_once_with(
        "conv_upd", title="Trimmed Title", archived=None, metadata=None, return_updated=False
    )


# ---------------------------------------------------------------------------
# goal overview
# ---------------------------------------------------------------------------


def test_start_conversation_goal_rejects_tenant_outside_goal_allowlist(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(feature_policy, "GOAL_FEATURE_TENANT_ALLOWLIST", frozenset({"contoso"}))
    app = _build_test_app(_test_user)
    client = TestClient(app)

    with (
        patch.object(
            conversation_views, "require_conversation_access", new=AsyncMock(return_value=None)
        ) as access_mock,
        patch.object(conversation_goals.GoalService, "create_goal", new=AsyncMock()) as create_mock,
    ):
        response = client.post(
            "/conversations/conv_goal/goal",
            json={"objective": "Book a meeting with Contact A at Account 1"},
        )

    assert response.status_code == 403
    assert response.json() == {"detail": "Goals are not enabled for this tenant."}
    access_mock.assert_not_awaited()
    create_mock.assert_not_awaited()


def test_get_conversation_goal_overview_rejects_tenant_outside_goal_allowlist(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(feature_policy, "GOAL_FEATURE_TENANT_ALLOWLIST", frozenset({"contoso"}))
    app = _build_test_app(_test_user)
    client = TestClient(app)

    with (
        patch.object(
            conversation_goals, "require_conversation_access", new=AsyncMock(return_value=None)
        ) as access_mock,
        patch.object(conversation_goals.GoalService, "get_latest_conversation_goal", new=AsyncMock()) as goal_mock,
    ):
        response = client.get("/conversations/conv_goal/goal")

    assert response.status_code == 403
    assert response.json() == {"detail": "Goals are not enabled for this tenant."}
    access_mock.assert_not_awaited()
    goal_mock.assert_not_awaited()


def test_start_conversation_goal_creates_active_goal_and_returns_panel_ready_response():
    app = _build_test_app(_test_goal_tenant_user)
    client = TestClient(app)
    snapshot = _make_goal_snapshot(conversation_id="conv_goal")
    event = _make_goal_event(conversation_id="conv_goal")

    def _capture_fire_and_forget(coroutine, **_kwargs):
        if asyncio.iscoroutine(coroutine):
            coroutine.close()

    with (
        patch.object(
            conversation_views, "require_conversation_access", new=AsyncMock(return_value=None)
        ) as access_mock,
        patch.object(
            conversations.ConversationService,
            "get_conversation",
            new=AsyncMock(return_value=_make_conversation(conversation_id="conv_goal")),
        ) as get_conversation_mock,
        patch.object(
            conversation_goals.GoalService, "create_goal", new=AsyncMock(return_value=snapshot)
        ) as create_mock,
        patch.object(
            conversation_goals,
            "create_and_enqueue_goal_start_follow_up",
            new=AsyncMock(return_value=None),
        ) as create_follow_up_mock,
        patch.object(
            conversation_goals, "fire_and_forget", side_effect=_capture_fire_and_forget
        ) as fire_and_forget_mock,
        patch.object(
            conversation_goals.GoalService,
            "list_recent_events",
            new=AsyncMock(return_value=[event]),
        ) as events_mock,
        patch.object(
            conversation_goals.GoalService,
            "list_continuations",
            new=AsyncMock(return_value=[]),
        ) as continuations_mock,
        patch.object(
            conversations.ConversationService,
            "get_marker",
            new=AsyncMock(return_value=None),
        ) as marker_mock,
    ):
        response = client.post(
            "/conversations/conv_goal/goal",
            json={
                "objective": "Book a meeting with Contact A at Account 1",
                "criteria": [{"title": "Confirm Contact A's availability"}],
            },
        )

    assert response.status_code == 201
    body = response.json()
    assert body["conversation_id"] == "conv_goal"
    assert body["goal"]["id"] == "goal_1"
    assert body["criteria"][0]["id"] == "gcrit_1"
    assert body["attention"] is None
    assert body["continuations"] == []
    assert body["timeline"][0]["id"] == "gevt_1"

    access_mock.assert_awaited_once_with(
        "conv_goal", canonical_test_user_id("auth0|user_test"), required_access_level="editor"
    )
    get_conversation_mock.assert_awaited_once_with("conv_goal")
    create_mock.assert_awaited_once()
    create_payload = create_mock.await_args.args[0]
    assert create_payload.conversation_id == "conv_goal"
    assert create_payload.created_by_user_id == canonical_test_user_id("auth0|user_test")
    assert create_payload.objective == "Book a meeting with Contact A at Account 1"
    assert create_payload.criteria[0].title == "Confirm Contact A's availability"
    assert create_payload.metadata["autonomy"] == "supervised"
    assert create_payload.metadata[GOAL_BUDGET_CONTEXT_METADATA_KEY]["funderSubject"]["subjectId"] == "contoso"
    create_follow_up_mock.assert_awaited_once_with(
        snapshot=snapshot,
        user_id=canonical_test_user_id("auth0|user_test"),
        agent_id="agent_1",
        model_policy_overlay=None,
        budget_context=tenant_budget_context("contoso"),
    )
    assert any(
        call.kwargs.get("description") == "generate conversation title" for call in fire_and_forget_mock.call_args_list
    )
    events_mock.assert_awaited_once_with("goal_1", limit=20)
    continuations_mock.assert_awaited_once_with("goal_1", limit=20)
    marker_mock.assert_awaited_once_with(goal_attention_marker_id("goal_1"))


def test_start_conversation_goal_returns_conflict_for_existing_active_goal():
    app = _build_test_app(_test_goal_tenant_user)
    client = TestClient(app)

    with (
        patch.object(conversation_views, "require_conversation_access", new=AsyncMock(return_value=None)),
        patch.object(
            conversations.ConversationService,
            "get_conversation",
            new=AsyncMock(return_value=_make_conversation(conversation_id="conv_goal")),
        ),
        patch.object(
            conversation_goals.GoalService,
            "create_goal",
            new=AsyncMock(side_effect=conversation_goals.ActiveGoalConflictError("already active")),
        ) as create_mock,
        patch.object(
            conversation_goals.GoalService, "list_recent_events", new=AsyncMock(return_value=[])
        ) as events_mock,
    ):
        response = client.post(
            "/conversations/conv_goal/goal",
            json={"objective": "Book a meeting with Contact A at Account 1"},
        )

    assert response.status_code == 409
    assert response.json() == {"detail": "already active"}
    create_mock.assert_awaited_once()
    events_mock.assert_not_awaited()


def test_pause_conversation_goal_returns_panel_ready_response():
    app = _build_test_app(_test_goal_tenant_user)
    client = TestClient(app)
    snapshot = _make_goal_snapshot(conversation_id="conv_goal", status="paused")
    event = _make_goal_event(conversation_id="conv_goal")

    with (
        patch.object(
            conversation_views, "require_conversation_access", new=AsyncMock(return_value=None)
        ) as access_mock,
        patch.object(
            conversations.ConversationService,
            "get_conversation",
            new=AsyncMock(return_value=_make_conversation(conversation_id="conv_goal")),
        ) as get_conversation_mock,
        patch.object(
            conversation_goals.GoalService,
            "pause_conversation_goal",
            new=AsyncMock(return_value=snapshot),
        ) as pause_mock,
        patch.object(
            conversation_goals.GoalService,
            "list_recent_events",
            new=AsyncMock(return_value=[event]),
        ) as events_mock,
        patch.object(
            conversation_goals.GoalService,
            "list_continuations",
            new=AsyncMock(return_value=[]),
        ),
        patch.object(conversations.ConversationService, "get_marker", new=AsyncMock(return_value=None)),
    ):
        response = client.post(
            "/conversations/conv_goal/goal/pause",
            json={"status_message": "Paused while waiting for user review."},
        )

    assert response.status_code == 200
    body = response.json()
    assert body["goal"]["status"] == "paused"
    assert body["goal"]["is_active"] is False
    assert body["goal"]["is_paused"] is True
    assert body["timeline"][0]["id"] == "gevt_1"

    access_mock.assert_awaited_once_with(
        "conv_goal", canonical_test_user_id("auth0|user_test"), required_access_level="editor"
    )
    get_conversation_mock.assert_awaited_once_with("conv_goal")
    pause_mock.assert_awaited_once_with(
        "conv_goal",
        user_id=canonical_test_user_id("auth0|user_test"),
        status_message="Paused while waiting for user review.",
    )
    events_mock.assert_awaited_once_with("goal_1", limit=20)


def test_check_now_conversation_goal_rejects_historical_agent_lab_before_enqueue():
    app = _build_test_app(_test_goal_tenant_user)
    client = TestClient(app)
    access_mock = AsyncMock(return_value=None)
    lab_guard = AsyncMock(
        side_effect=HTTPException(
            status_code=409,
            detail="Agent Lab session is read-only because these candidates are no longer available: Removed candidate",
        )
    )
    conversation = _make_conversation(conversation_id="conv_goal")

    with (
        patch.object(conversation_views, "require_conversation_access", new=access_mock),
        patch.object(conversations.ConversationService, "get_conversation", new=AsyncMock(return_value=conversation)),
        patch.object(conversations.agent_lab_sessions, "require_writable_agent_lab_conversation", new=lab_guard),
        patch.object(conversation_goals.GoalService, "get_latest_conversation_goal", new=AsyncMock()) as get_goal_mock,
        patch.object(conversation_goals, "enqueue_goal_check_now", new=AsyncMock()) as enqueue_mock,
    ):
        response = client.post("/conversations/conv_goal/goal/check-now")

    assert response.status_code == 409
    assert response.json()["detail"].startswith("Agent Lab session is read-only")
    access_mock.assert_awaited_once_with(
        "conv_goal",
        canonical_test_user_id("auth0|user_test"),
        required_access_level="editor",
    )
    lab_guard.assert_awaited_once_with(conversation)
    get_goal_mock.assert_not_awaited()
    enqueue_mock.assert_not_awaited()


def test_update_conversation_goal_returns_panel_ready_response():
    app = _build_test_app(_test_goal_tenant_user)
    client = TestClient(app)
    snapshot = _make_goal_snapshot(conversation_id="conv_goal")
    updated_snapshot = snapshot.model_copy(
        update={
            "goal": snapshot.goal.model_copy(
                update={
                    "objective": "Book a meeting with Contact A and send the prep note",
                    "extra_metadata": {"autonomy": "autonomous"},
                }
            )
        }
    )
    event = _make_goal_event(conversation_id="conv_goal").model_copy(
        update={"event_type": "details_updated", "payload": {"summary": "The user expanded the scope."}}
    )

    with (
        patch.object(
            conversation_views, "require_conversation_access", new=AsyncMock(return_value=None)
        ) as access_mock,
        patch.object(
            conversations.ConversationService,
            "get_conversation",
            new=AsyncMock(return_value=_make_conversation(conversation_id="conv_goal")),
        ),
        patch.object(
            conversation_goals.GoalService,
            "get_latest_conversation_goal",
            new=AsyncMock(return_value=snapshot),
        ) as get_goal_mock,
        patch.object(
            conversation_goals.GoalService,
            "update_goal_details",
            new=AsyncMock(return_value=updated_snapshot),
        ) as update_mock,
        patch.object(
            conversation_goals.GoalService,
            "list_recent_events",
            new=AsyncMock(return_value=[event]),
        ),
        patch.object(
            conversation_goals.GoalService,
            "list_continuations",
            new=AsyncMock(return_value=[]),
        ),
        patch.object(conversations.ConversationService, "get_marker", new=AsyncMock(return_value=None)),
    ):
        response = client.patch(
            "/conversations/conv_goal/goal",
            json={
                "expected_version": 3,
                "summary": "The user expanded the scope.",
                "objective": "Book a meeting with Contact A and send the prep note",
                "autonomy": "autonomous",
            },
        )

    assert response.status_code == 200
    body = response.json()
    assert body["goal"]["objective"] == "Book a meeting with Contact A and send the prep note"
    assert body["timeline"][0]["event_type"] == "details_updated"
    access_mock.assert_awaited_once_with(
        "conv_goal", canonical_test_user_id("auth0|user_test"), required_access_level="editor"
    )
    get_goal_mock.assert_awaited_once_with("conv_goal")
    update_mock.assert_awaited_once()
    payload = update_mock.await_args.args[1]
    assert payload.expected_version == 3
    assert payload.actor_type == "user"
    assert payload.actor_id == canonical_test_user_id("auth0|user_test")
    assert payload.summary == "The user expanded the scope."
    assert payload.objective == "Book a meeting with Contact A and send the prep note"
    assert payload.metadata == {"autonomy": "autonomous"}


def test_update_conversation_goal_stops_if_authorized_conversation_disappears():
    app = _build_test_app(_test_goal_tenant_user)
    client = TestClient(app)
    get_goal_mock = AsyncMock()

    with (
        patch.object(conversation_views, "require_conversation_access", new=AsyncMock(return_value=None)),
        patch.object(conversations.ConversationService, "get_conversation", new=AsyncMock(return_value=None)),
        patch.object(conversation_goals.GoalService, "get_latest_conversation_goal", new=get_goal_mock),
    ):
        response = client.patch(
            "/conversations/conv_goal/goal",
            json={
                "expected_version": 3,
                "summary": "The user expanded the scope.",
                "objective": "Book a meeting with Contact A",
            },
        )

    assert response.status_code == 404
    assert response.json()["detail"] == "Conversation conv_goal not found"
    get_goal_mock.assert_not_awaited()


@pytest.mark.parametrize(
    ("error", "expected_status", "expected_detail"),
    [
        (GoalVersionConflictError("goal_1", 2, 3), 409, "version conflict"),
        (
            GoalServiceError("Cannot update details while goal goal_1 is completed"),
            400,
            "Cannot update details while goal goal_1 is completed",
        ),
    ],
)
def test_update_conversation_goal_maps_service_errors(error, expected_status, expected_detail):
    app = _build_test_app(_test_goal_tenant_user)
    client = TestClient(app)
    snapshot = _make_goal_snapshot(conversation_id="conv_goal")

    with (
        patch.object(conversation_views, "require_conversation_access", new=AsyncMock(return_value=None)),
        patch.object(
            conversations.ConversationService,
            "get_conversation",
            new=AsyncMock(return_value=_make_conversation(conversation_id="conv_goal")),
        ),
        patch.object(
            conversation_goals.GoalService,
            "get_latest_conversation_goal",
            new=AsyncMock(return_value=snapshot),
        ),
        patch.object(
            conversation_goals.GoalService,
            "update_goal_details",
            new=AsyncMock(side_effect=error),
        ),
    ):
        response = client.patch(
            "/conversations/conv_goal/goal",
            json={
                "expected_version": 3,
                "summary": "The user expanded the scope.",
                "objective": "Book a meeting with Contact A and send the prep note",
            },
        )

    assert response.status_code == expected_status
    assert expected_detail in response.json()["detail"]


def test_get_conversation_goal_overview_returns_panel_ready_latest_goal():
    app = _build_test_app(_test_goal_tenant_user)
    client = TestClient(app)
    snapshot = _make_goal_snapshot(conversation_id="conv_goal")
    event = _make_goal_event(conversation_id="conv_goal")
    marker = _make_marker(
        marker_id=goal_attention_marker_id("goal_1"),
        conversation_id="conv_goal",
        kind="needs_reply",
        source_type="goal",
        source_id="goal_1",
        value={"goal_id": "goal_1"},
    )

    with (
        patch.object(
            conversation_goals, "require_conversation_access", new=AsyncMock(return_value=None)
        ) as access_mock,
        patch.object(
            conversations.ConversationService,
            "get_conversation",
            new=AsyncMock(return_value=_make_conversation(conversation_id="conv_goal")),
        ) as get_conversation_mock,
        patch.object(
            conversation_goals.GoalService,
            "get_latest_conversation_goal",
            new=AsyncMock(return_value=snapshot),
        ) as goal_mock,
        patch.object(
            conversation_goals.GoalService,
            "list_recent_events",
            new=AsyncMock(return_value=[event]),
        ) as events_mock,
        patch.object(
            conversation_goals.GoalService,
            "list_continuations",
            new=AsyncMock(return_value=[]),
        ) as continuations_mock,
        patch.object(
            conversations.ConversationService,
            "get_marker",
            new=AsyncMock(return_value=marker),
        ) as marker_mock,
    ):
        response = client.get("/conversations/conv_goal/goal")

    assert response.status_code == 200
    body = response.json()
    assert body["conversation_id"] == "conv_goal"
    elapsed_seconds = body["goal"].pop("elapsed_seconds")
    assert isinstance(elapsed_seconds, int)
    assert body["goal"] == {
        "id": "goal_1",
        "conversation_id": "conv_goal",
        "objective": "Book a meeting with Contact A at Account 1",
        "autonomy": "supervised",
        "status": "waiting",
        "version": 3,
        "created_by_user_id": canonical_test_user_id("auth0|user_test"),
        "current_summary": "Drafted the invite and need a confirmation before sending.",
        "current_status_message": "Approve the calendar invite before I send it.",
        "journal": None,
        "deadline_at": None,
        "created_at": "2026-06-18T12:00:00+00:00",
        "updated_at": "2026-06-18T12:00:00+00:00",
        "completed_at": None,
        "cancelled_at": None,
        "archived_at": None,
        "seconds_until_deadline": None,
        "is_overdue": False,
        "is_active": True,
        "is_paused": False,
        "is_archived": False,
    }
    assert body["criteria"][0]["id"] == "gcrit_1"
    assert body["criteria"][0]["evidence"][0]["source_id"] == "tool_1"
    assert "metadata" not in body["criteria"][0]
    assert "metadata" not in body["criteria"][0]["evidence"][0]
    assert body["attention"]["id"] == goal_attention_marker_id("goal_1")
    assert body["attention"]["kind"] == "needs_reply"
    assert "value" not in body["attention"]
    assert body["continuations"] == []
    assert body["timeline"][0]["id"] == "gevt_1"
    assert body["timeline"][0]["outcome"] == "ask_user"
    assert "payload" not in body["timeline"][0]

    access_mock.assert_awaited_once_with("conv_goal", canonical_test_user_id("auth0|user_test"))
    get_conversation_mock.assert_awaited_once_with("conv_goal")
    goal_mock.assert_awaited_once_with("conv_goal")
    events_mock.assert_awaited_once_with("goal_1", limit=20)
    continuations_mock.assert_awaited_once_with("goal_1", limit=20)
    marker_mock.assert_awaited_once_with(goal_attention_marker_id("goal_1"))


def test_get_conversation_goal_overview_keeps_completed_goal_visible():
    app = _build_test_app(_test_goal_tenant_user)
    client = TestClient(app)
    snapshot = _make_goal_snapshot(conversation_id="conv_goal", status="completed")
    event = _make_goal_event(conversation_id="conv_goal")

    with (
        patch.object(conversation_goals, "require_conversation_access", new=AsyncMock(return_value=None)),
        patch.object(
            conversations.ConversationService,
            "get_conversation",
            new=AsyncMock(return_value=_make_conversation(conversation_id="conv_goal")),
        ),
        patch.object(
            conversation_goals.GoalService,
            "get_latest_conversation_goal",
            new=AsyncMock(return_value=snapshot),
        ) as goal_mock,
        patch.object(
            conversation_goals.GoalService,
            "list_recent_events",
            new=AsyncMock(return_value=[event]),
        ) as events_mock,
        patch.object(
            conversation_goals.GoalService,
            "list_continuations",
            new=AsyncMock(return_value=[]),
        ) as continuations_mock,
        patch.object(conversations.ConversationService, "get_marker", new=AsyncMock(return_value=None)) as marker_mock,
    ):
        response = client.get("/conversations/conv_goal/goal")

    assert response.status_code == 200
    body = response.json()
    assert body["goal"]["status"] == "completed"
    assert body["goal"]["completed_at"] == "2026-06-18T12:00:00+00:00"
    assert body["goal"]["elapsed_seconds"] == 0
    assert body["goal"]["is_active"] is False
    assert body["goal"]["is_archived"] is False
    assert body["continuations"] == []
    assert body["timeline"][0]["id"] == "gevt_1"
    assert body["attention"] is None
    goal_mock.assert_awaited_once_with("conv_goal")
    events_mock.assert_awaited_once_with("goal_1", limit=20)
    continuations_mock.assert_awaited_once_with("goal_1", limit=20)
    marker_mock.assert_awaited_once_with(goal_attention_marker_id("goal_1"))


def test_get_conversation_goal_overview_returns_empty_shape_without_goal():
    app = _build_test_app(_test_goal_tenant_user)
    client = TestClient(app)

    with (
        patch.object(conversation_goals, "require_conversation_access", new=AsyncMock(return_value=None)),
        patch.object(
            conversations.ConversationService,
            "get_conversation",
            new=AsyncMock(return_value=_make_conversation(conversation_id="conv_goal")),
        ),
        patch.object(
            conversation_goals.GoalService,
            "get_latest_conversation_goal",
            new=AsyncMock(return_value=None),
        ) as goal_mock,
        patch.object(
            conversation_goals.GoalService, "list_recent_events", new=AsyncMock(return_value=[])
        ) as events_mock,
        patch.object(conversations.ConversationService, "get_marker", new=AsyncMock(return_value=None)) as marker_mock,
    ):
        response = client.get("/conversations/conv_goal/goal")

    assert response.status_code == 200
    assert response.json() == {
        "conversation_id": "conv_goal",
        "goal": None,
        "criteria": [],
        "attention": None,
        "continuations": [],
        "timeline": [],
        "timeline_total": 0,
    }
    goal_mock.assert_awaited_once_with("conv_goal")
    events_mock.assert_not_awaited()
    marker_mock.assert_not_awaited()


# ---------------------------------------------------------------------------
# markers
# ---------------------------------------------------------------------------


def test_resolve_conversation_marker_resolves_visible_marker():
    app = _build_test_app(_test_user)
    client = TestClient(app)
    resolved = _make_marker(
        marker_id="cm_review_1",
        conversation_id="conv_review",
        user_id=None,
        state="resolved",
        resolved_at=datetime(2026, 4, 26, 12, 0, tzinfo=timezone.utc),
    )

    with (
        patch.object(
            conversation_markers,
            "require_conversation_access",
            new=AsyncMock(return_value=None),
        ) as access_mock,
        patch.object(
            conversations.ConversationService,
            "get_marker",
            new=AsyncMock(return_value=resolved),
        ) as get_marker_mock,
        patch.object(
            conversations.ConversationService,
            "resolve_marker",
            new=AsyncMock(return_value=resolved),
        ) as resolve_marker_mock,
    ):
        response = client.post("/conversations/conv_review/markers/cm_review_1/resolve")

    assert response.status_code == 200
    body = response.json()
    assert body["id"] == "cm_review_1"
    assert body["conversation_id"] == "conv_review"
    assert body["state"] == "resolved"
    access_mock.assert_awaited_once_with(
        "conv_review",
        canonical_test_user_id("auth0|user_test"),
        required_access_level="editor",
    )
    get_marker_mock.assert_awaited_once_with("cm_review_1")
    resolve_marker_mock.assert_awaited_once_with("cm_review_1")


def test_resolve_conversation_marker_rejects_marker_for_another_conversation():
    app = _build_test_app(_test_user)
    client = TestClient(app)
    marker = _make_marker(
        marker_id="cm_review_1",
        conversation_id="conv_other",
        user_id=None,
    )

    with (
        patch.object(conversation_markers, "require_conversation_access", new=AsyncMock(return_value=None)),
        patch.object(
            conversations.ConversationService,
            "get_marker",
            new=AsyncMock(return_value=marker),
        ),
        patch.object(
            conversations.ConversationService,
            "resolve_marker",
            new=AsyncMock(),
        ) as resolve_marker_mock,
    ):
        response = client.post("/conversations/conv_review/markers/cm_review_1/resolve")

    assert response.status_code == 404
    resolve_marker_mock.assert_not_awaited()


def test_resolve_conversation_marker_rejects_marker_for_another_user():
    app = _build_test_app(_test_user)
    client = TestClient(app)
    marker = _make_marker(
        marker_id="cm_review_1",
        conversation_id="conv_review",
        user_id=canonical_test_user_id("auth0|other_user"),
    )

    with (
        patch.object(conversation_markers, "require_conversation_access", new=AsyncMock(return_value=None)),
        patch.object(
            conversations.ConversationService,
            "get_marker",
            new=AsyncMock(return_value=marker),
        ),
        patch.object(
            conversations.ConversationService,
            "resolve_marker",
            new=AsyncMock(),
        ) as resolve_marker_mock,
    ):
        response = client.post("/conversations/conv_review/markers/cm_review_1/resolve")

    assert response.status_code == 404
    resolve_marker_mock.assert_not_awaited()


def test_dismiss_conversation_attention_resolves_markers():
    app = _build_test_app(_test_user)
    client = TestClient(app)
    resolved = _make_marker(
        marker_id="cm_review_1",
        conversation_id="conv_review",
        user_id=None,
        state="resolved",
        resolved_at=datetime(2026, 4, 26, 12, 0, tzinfo=timezone.utc),
    )
    with (
        patch.object(
            conversation_markers,
            "require_conversation_access",
            new=AsyncMock(return_value=None),
        ) as access_mock,
        patch.object(
            conversations.ConversationService,
            "resolve_attention_markers",
            new=AsyncMock(return_value=[resolved]),
        ) as resolve_markers_mock,
    ):
        response = client.post(
            "/conversations/conv_review/attention/dismiss",
            json={"marker_ids": ["cm_review_1"]},
        )

    assert response.status_code == 200
    body = response.json()
    assert body["markers"][0]["id"] == "cm_review_1"
    assert body["markers"][0]["state"] == "resolved"
    assert "dismissed_attention_item_keys" not in body
    access_mock.assert_awaited_once_with(
        "conv_review",
        canonical_test_user_id("auth0|user_test"),
        required_access_level="editor",
    )
    resolve_markers_mock.assert_awaited_once_with(
        conversation_id="conv_review",
        user_id=canonical_test_user_id("auth0|user_test"),
        marker_ids=["cm_review_1"],
    )


def test_dismiss_conversation_attention_resolves_complete_marker_set():
    app = _build_test_app(_test_user)
    client = TestClient(app)
    marker_ids = [f"cm_review_{index}" for index in range(101)]
    resolved_markers = [
        _make_marker(
            marker_id=marker_id,
            conversation_id="conv_review",
            state="resolved",
            resolved_at=datetime(2026, 4, 26, 12, 0, tzinfo=timezone.utc),
        )
        for marker_id in marker_ids
    ]

    with (
        patch.object(
            conversation_markers,
            "require_conversation_access",
            new=AsyncMock(return_value=None),
        ),
        patch.object(
            conversations.ConversationService,
            "resolve_attention_markers",
            new=AsyncMock(return_value=resolved_markers),
        ),
    ):
        response = client.post(
            "/conversations/conv_review/attention/dismiss",
            json={"marker_ids": marker_ids},
        )

    assert response.status_code == 200
    body = response.json()
    assert len(body["markers"]) == 101
    assert [marker["id"] for marker in body["markers"]] == marker_ids
    assert {marker["state"] for marker in body["markers"]} == {"resolved"}


def test_dismiss_conversation_attention_maps_invalid_batch_to_not_found():
    app = _build_test_app(_test_user)
    client = TestClient(app)

    with (
        patch.object(conversation_markers, "require_conversation_access", new=AsyncMock(return_value=None)),
        patch.object(
            conversations.ConversationService,
            "resolve_attention_markers",
            new=AsyncMock(return_value=None),
        ),
    ):
        response = client.post(
            "/conversations/conv_review/attention/dismiss",
            json={"marker_ids": ["cm_invalid_1"]},
        )

    assert response.status_code == 404


def test_dismiss_conversation_attention_rejects_markerless_dismissal_keys():
    app = _build_test_app(_test_user)
    client = TestClient(app)
    with patch.object(conversation_markers, "require_conversation_access", new=AsyncMock()) as access_mock:
        response = client.post(
            "/conversations/conv_review/attention/dismiss",
            json={"dismissed_attention_item_keys": ["conv_review:fallback"]},
        )

    assert response.status_code == 422
    access_mock.assert_not_awaited()


def test_dismiss_conversation_attention_rejects_duplicate_marker_ids():
    app = _build_test_app(_test_user)
    client = TestClient(app)
    with patch.object(conversation_markers, "require_conversation_access", new=AsyncMock()) as access_mock:
        response = client.post(
            "/conversations/conv_review/attention/dismiss",
            json={"marker_ids": ["cm_review_1", "cm_review_1"]},
        )

    assert response.status_code == 422
    access_mock.assert_not_awaited()


def test_dismiss_conversation_attention_rejects_empty_payload():
    app = _build_test_app(_test_user)
    client = TestClient(app)

    with patch.object(conversation_markers, "require_conversation_access", new=AsyncMock()) as access_mock:
        response = client.post("/conversations/conv_review/attention/dismiss", json={})

    assert response.status_code == 422
    access_mock.assert_not_awaited()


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
    mark_read_mock.assert_awaited_once_with("conv_read", canonical_test_user_id("auth0|user_test"))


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
    last_message_at = datetime(2026, 4, 26, 13, 30, tzinfo=timezone.utc)
    conv = ConversationData(
        id="conv_origin",
        title="Origin",
        agent_id="agent_1",
        owner_user_id=canonical_test_user_id("auth0|user_test"),
        metadata={"surface": "playground"},
        created_at=datetime.now(timezone.utc),
        updated_at=datetime.now(timezone.utc),
        origin_type="user_chat",
        origin_id="play_123",
        origin_metadata={"recording_url": "https://example.com/r"},
        last_read_at=last_read_at,
        last_message_at=last_message_at,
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
        ) as get_conversation_mock,
    ):
        response = client.get("/conversations/conv_origin")

    assert response.status_code == 200
    body = response.json()
    assert body["origin_type"] == "user_chat"
    assert body["origin_id"] == "play_123"
    assert body["origin_metadata"] == {"recording_url": "https://example.com/r"}
    assert body["last_read_at"] == last_read_at.isoformat()
    assert body["last_message_at"] == last_message_at.isoformat()
    get_conversation_mock.assert_awaited_once_with("conv_origin", user_id=canonical_test_user_id("auth0|user_test"))


def test_list_conversations_exposes_last_message_at():
    """Regression: the list summary must surface ``last_message_at`` so the SPA
    compares ``last_read_at`` against the user-visible bump column (not
    ``updated_at``, which churns on background tool/system activity).
    """
    app = _build_test_app(_test_user)
    client = TestClient(app)

    last_message_at = datetime(2026, 5, 14, 10, 0, tzinfo=timezone.utc)
    convs = [
        _make_conversation(
            conversation_id="conv_unread",
            title="Unread",
            last_message_at=last_message_at,
        ),
        _make_conversation(conversation_id="conv_no_msg", title="No message yet"),
    ]
    with (
        patch.object(
            conversations.ConversationService,
            "list_conversation_page",
            new=AsyncMock(return_value=ConversationPage(convs, False)),
        ),
        patch.object(
            conversations.ConversationService,
            "count_conversations",
            new=AsyncMock(return_value=2),
        ),
    ):
        response = client.get("/conversations", params={"limit": 10})

    assert response.status_code == 200
    body = response.json()
    assert body["conversations"][0]["last_message_at"] == last_message_at.isoformat()
    assert body["conversations"][1]["last_message_at"] is None


def test_snapshot_signature_ignores_run_freshness_churn() -> None:
    """Routine run freshness updates should not emit duplicate stream updates."""
    base = {
        "conversation": {"id": "c1"},
        "messages": [],
        "runs": [
            {
                "id": "r1",
                "status": "running",
                "started_at": "2026-04-26T10:00:00+00:00",
                "updated_at": "2026-04-26T10:00:00+00:00",
            }
        ],
        "markers": [],
        "is_active": True,
        "active_run_ids": ["r1"],
        "cursor": {
            "max_seq": 5,
            "part_count": 5,
            "run_count": 1,
            "marker_count": 0,
            "conversation_updated_at": "2026-04-26T10:00:00+00:00",
            "run_statuses": {"r1": "running"},
            "active_run_ids": ["r1"],
            "streaming_part_ids": [],
        },
    }
    bumped = {
        **base,
        "runs": [
            {
                **base["runs"][0],
                "updated_at": "2026-04-26T10:00:30+00:00",
            }
        ],
    }

    assert stream_projection.snapshot_signature(base) == stream_projection.snapshot_signature(bumped)


def test_snapshot_signature_changes_on_status_transition() -> None:
    """The signature MUST flip when a run's ``status`` changes — that's the
    user-visible signal the dedup is supposed to surface."""
    running = {
        "conversation": {"id": "c1"},
        "messages": [],
        "runs": [{"id": "r1", "status": "running", "updated_at": "t0"}],
        "markers": [],
        "is_active": True,
        "active_run_ids": ["r1"],
        "cursor": {"max_seq": 0},
    }
    completed = {**running, "runs": [{"id": "r1", "status": "completed", "updated_at": "t0"}]}
    assert stream_projection.snapshot_signature(running) != stream_projection.snapshot_signature(completed)


def test_snapshot_signature_excludes_full_tool_payload_from_internal_parts() -> None:
    first = _make_part(
        part_id="tool_part",
        part_type="tool_request",
        input_data={"payload": "a" * 100_000},
        output_data={"result": "b" * 100_000},
    )
    second = _make_part(
        part_id="tool_part",
        part_type="tool_request",
        input_data={"payload": "c" * 100_000},
        output_data={"result": "d" * 100_000},
    )
    second.started_at = first.started_at
    second.completed_at = first.completed_at
    first_snapshot = {"_parts": [stream_projection.part_payload(first)]}
    second_snapshot = {"_parts": [stream_projection.part_payload(second)]}

    first_signature = stream_projection.snapshot_signature(first_snapshot)
    second_signature = stream_projection.snapshot_signature(second_snapshot)
    assert first_signature == second_signature


def test_topic_filter_requires_tenant_scope():
    client = TestClient(_build_test_app(_test_user))
    response = client.get("/conversations", params={"topic_id": "other"})
    assert response.status_code == 400
    assert response.json()["detail"] == "Topic filters require tenant scope"
    invalid = client.get("/conversations", params={"topic_id": "", "scope": "tenant"})
    assert invalid.status_code == 422
    assert invalid.json()["detail"][0]["loc"] == ["query", "topic_id"]


@pytest.mark.parametrize(
    (
        "content",
        "source_type",
        "metadata",
        "draft_ids",
        "private_call_ids",
        "delegated_call_ids",
        "secret",
        "redacted",
    ),
    [
        (
            '{"artifact_type":"draft_email","artifact_id":"art_private123","content":"unpublished body"}',
            "assistant",
            {},
            frozenset({"art_private123"}),
            frozenset(),
            frozenset(),
            "unpublished body",
            True,
        ),
        (
            "api_key=top-secret-value",
            "assistant",
            {},
            frozenset(),
            frozenset(),
            frozenset(),
            "top-secret-value",
            True,
        ),
        (
            "private tool data",
            "tool",
            {"message_index": 1, "tool_call_id": "call_private"},
            frozenset(),
            frozenset({"call_private"}),
            frozenset(),
            "private tool data",
            True,
        ),
        (
            "clean unrelated tool data",
            "tool",
            {"message_index": 1, "tool_call_id": "call_clean"},
            frozenset(),
            frozenset({"call_private"}),
            frozenset(),
            None,
            False,
        ),
        (
            "legacy tool item without its id",
            "tool",
            {"message_index": 1},
            frozenset(),
            frozenset({"call_private"}),
            frozenset(),
            "legacy tool item without its id",
            True,
        ),
        (
            "conflicting tool identities",
            "tool",
            {"message_index": 1, "tool_call_id": "call_clean", "tool_use_id": "toolu_other"},
            frozenset(),
            frozenset({"call_private"}),
            frozenset(),
            "conflicting tool identities",
            True,
        ),
        (
            "clean context beside an unrelated private call",
            "assistant",
            {},
            frozenset(),
            frozenset({"call_private"}),
            frozenset(),
            None,
            False,
        ),
        (
            '{"artifact_type":"report","id":"art_public","content":{"body":"published"}}',
            "assistant",
            {},
            frozenset(),
            frozenset(),
            frozenset(),
            None,
            False,
        ),
        (
            '{"artifact_type":"report","id":"art_public","content":{"body":"historical child"}}',
            "assistant",
            {},
            frozenset(),
            frozenset(),
            frozenset({"call_private_context"}),
            "historical child",
            True,
        ),
        (
            "clean " + "x" * 5000,
            "assistant",
            {"tag": "x" * 5000, "nested": {"values": [{"annotation": "clean"}]}},
            frozenset(),
            frozenset({"call_private"}),
            frozenset(),
            None,
            False,
        ),
    ],
)
def test_get_conversation_context_usage_detail_redacts_private_and_preserves_long_clean_items(
    content,
    source_type,
    metadata,
    draft_ids,
    private_call_ids,
    delegated_call_ids,
    secret,
    redacted,
):
    from agentflow_core.streaming.artifact_draft_projection import ArtifactPrivacyContext

    app = _build_test_app(_test_user)
    client = TestClient(app)
    metric = _make_metric(
        call_id="call_private_context",
        custom_metrics={
            "primary_input_tokens": 12,
            "primary_context_window_size": 100,
            CONTEXT_USAGE_SUMMARY_METRIC_KEY: {
                "version": 1,
                "context_window_tokens": 100,
                "detail_available": True,
                "categories": [{"id": "conversation", "label": "Conversation", "tokens": 12, "item_count": 1}],
            },
            CONTEXT_USAGE_DETAIL_METRIC_KEY: {
                "version": 1,
                "model": "openai/gpt-5.4",
                "categories": [
                    {
                        "id": "conversation",
                        "label": "Conversation",
                        "tokens": 12,
                        "items": [
                            {
                                "id": "conversation-1",
                                "label": "Assistant message 1",
                                "source_type": source_type,
                                "tokens": 12,
                                "content": content,
                                "metadata": metadata,
                                "render_order": 0,
                            },
                            {
                                "id": "conversation-2",
                                "label": "Safe neighbor",
                                "source_type": "user_message",
                                "tokens": 6,
                                "content": "A safe neighboring context item.",
                                "metadata": {},
                                "render_order": 1,
                            },
                        ],
                    }
                ],
            },
        },
    )
    mock_db = AsyncMock()
    mock_db.get_execution_metrics = AsyncMock(return_value=[metric])
    candidate = _make_conversation(
        origin_type="agent_lab",
        metadata=_agent_lab_metadata(experiment_id="conv_parent", candidate_id="candidate-main"),
    )
    privacy = ArtifactPrivacyContext(
        draft_ids=draft_ids,
        delegated_call_ids=delegated_call_ids,
        producer_types={},
        private_result_call_ids=private_call_ids,
    )
    load_privacy = AsyncMock(return_value=privacy)
    with (
        patch.object(conversation_inspection, "require_conversation_access", new=AsyncMock(return_value=None)),
        patch.object(conversations.ConversationService, "get_conversation", new=AsyncMock(return_value=candidate)),
        patch.object(conversation_inspection, "ExecutionMetricStore", side_effect=lambda owner: owner),
        patch.object(conversation_inspection, "get_database", new=AsyncMock(return_value=mock_db)),
        patch.object(conversation_inspection, "load_artifact_privacy_context", new=load_privacy),
    ):
        response = client.get("/conversations/conv_1/context-usage/call_private_context")

    assert response.status_code == 200
    expected_call_ids = ["call_private_context"]
    tool_call_id = metadata.get("tool_call_id") if source_type == "tool" else None
    if isinstance(tool_call_id, str) and tool_call_id and tool_call_id == tool_call_id.strip():
        expected_call_ids.append(tool_call_id)
    load_privacy.assert_awaited_once_with("conv_1", call_ids=expected_call_ids)
    detail = response.json()["detail"]
    item, sibling = detail["categories"][0]["items"]
    assert detail["ordered_items"] == [item, sibling]
    assert sibling["content"] == "A safe neighboring context item."
    if redacted:
        assert item["label"] == "Redacted context item"
        assert item["content"].startswith("[Redacted:")
        assert set(item["metadata"]) == {"redaction_reason"}
        assert secret not in response.text
    else:
        assert item["content"] == content
        assert item["metadata"] == metadata


@pytest.mark.parametrize(
    (
        "arguments",
        "producer_types",
        "private_call_ids",
        "contains_sensitive",
        "redacted",
        "secret",
        "legacy_snapshot",
    ),
    [
        ('{"api_key":"opaque-secret"}', {}, frozenset(), True, True, "opaque-secret", False),
        ('{"credentials":{"username":"u","value":"opaque"}}', {}, frozenset(), True, True, "opaque", True),
        ('{"password":12345}', {}, frozenset(), True, True, "12345", False),
        (
            '{"artifact_type":"draft_email","id":"art_child","content":"unpublished body"}',
            {"call_context_lookup": "draft_email"},
            frozenset(),
            False,
            True,
            "unpublished body",
            True,
        ),
        ('{"query":"current weather"}', {}, frozenset(), False, False, None, False),
    ],
)
def test_context_usage_route_redacts_json_encoded_tool_argument_secrets(
    arguments,
    producer_types,
    private_call_ids,
    contains_sensitive,
    redacted,
    secret,
    legacy_snapshot,
    monkeypatch,
):
    from agentflow_core.context.message_roles import MessageRole
    from agentflow_core.streaming.artifact_draft_projection import ArtifactPrivacyContext

    monkeypatch.setattr(
        "agentflow_core.llm.context_snapshot.usage_helpers.count_local_tokens",
        lambda **kwargs: max(1, len(kwargs["text"].split())),
    )
    monkeypatch.setattr("agentflow_core.llm.context_snapshot.get_model_context_window", lambda _model: 200_000)
    snapshot = build_context_usage_snapshot(
        model="openai/gpt-5.4",
        messages=[
            {
                "role": MessageRole.ASSISTANT,
                "content": "Checking this request.",
                "tool_calls": [
                    {
                        "id": "call_context_lookup",
                        "type": "function",
                        "function": {"name": "lookup", "arguments": arguments},
                    }
                ],
            },
            {
                "role": MessageRole.TOOL,
                "tool_call_id": "call_context_lookup",
                "name": "lookup",
                "content": '{"status":"ok"}',
            },
        ],
        tools=[],
    )
    assistant_snapshot_item = snapshot["detail"]["categories"][-1]["items"][0]
    assert assistant_snapshot_item["metadata"]["_assistant_tool_call_ids"] == ["call_context_lookup"]
    assert assistant_snapshot_item["metadata"]["_contains_sensitive_data"] is contains_sensitive
    if legacy_snapshot:
        for category in snapshot["detail"]["categories"]:
            for item in category["items"]:
                for key in ("_privacy_scan_version", "_contains_sensitive_data", "_assistant_tool_call_ids"):
                    item["metadata"].pop(key, None)
    input_tokens = sum(category["tokens"] for category in snapshot["summary"]["categories"])
    metric = _make_metric(
        call_id="call_private_context",
        custom_metrics={
            "primary_input_tokens": input_tokens,
            "primary_context_window_size": 200_000,
            CONTEXT_USAGE_SUMMARY_METRIC_KEY: snapshot["summary"],
            CONTEXT_USAGE_DETAIL_METRIC_KEY: snapshot["detail"],
        },
    )
    mock_db = AsyncMock()
    mock_db.get_execution_metrics = AsyncMock(return_value=[metric])
    candidate = _make_conversation(
        origin_type="agent_lab",
        metadata=_agent_lab_metadata(experiment_id="conv_parent", candidate_id="candidate-main"),
    )
    privacy = ArtifactPrivacyContext(
        draft_ids=frozenset(),
        delegated_call_ids=frozenset(),
        producer_types=producer_types,
        private_result_call_ids=private_call_ids,
    )
    load_privacy = AsyncMock(return_value=privacy)
    app = _build_test_app(_test_user)
    client = TestClient(app)
    with (
        patch.object(conversation_inspection, "require_conversation_access", new=AsyncMock(return_value=None)),
        patch.object(conversations.ConversationService, "get_conversation", new=AsyncMock(return_value=candidate)),
        patch.object(conversation_inspection, "ExecutionMetricStore", side_effect=lambda owner: owner),
        patch.object(conversation_inspection, "get_database", new=AsyncMock(return_value=mock_db)),
        patch.object(conversation_inspection, "load_artifact_privacy_context", new=load_privacy),
    ):
        response = client.get("/conversations/conv_1/context-usage/call_private_context")

    assert response.status_code == 200
    load_privacy.assert_awaited_once_with("conv_1", call_ids=["call_private_context", "call_context_lookup"])
    detail = response.json()["detail"]
    assistant_item, tool_item = detail["categories"][-1]["items"]
    assert detail["ordered_items"] == [assistant_item, tool_item]
    if redacted:
        assert assistant_item["label"] == "Redacted context item"
        assert assistant_item["content"].startswith("[Redacted:")
        assert secret not in response.text
    else:
        assert assistant_item["content"] == snapshot["detail"]["categories"][-1]["items"][0]["content"]
        assert assistant_item["metadata"] == {"message_index": 0}
    assert tool_item["content"] == '{"status":"ok"}'
    assert tool_item["metadata"] == {"message_index": 1, "tool_call_id": "call_context_lookup"}


def test_truncation_cannot_cancel_or_replace_a_turn_while_new_input_is_being_admitted():
    client = TestClient(_build_test_app(_test_user))
    part = _make_part(part_id="user", conversation_id="conversation", part_type="user", seq=1, content="Question")
    cancel = AsyncMock()
    truncate = AsyncMock()
    with (
        patch.object(conversation_views, "require_conversation_access", new=AsyncMock()),
        patch.object(
            conversations.ConversationService,
            "get_conversation",
            new=AsyncMock(return_value=_make_conversation(conversation_id="conversation")),
        ),
        patch.object(conversations.ConversationService, "get_conversation_part", new=AsyncMock(return_value=part)),
        patch.object(conversations, "try_acquire_request_lock", new=AsyncMock(return_value=None)),
        patch.object(conversations, "cancel_active_runs_for_conversation", new=cancel),
        patch.object(root_turn, "truncate_from_user_part", new=truncate),
    ):
        response = client.delete("/conversations/conversation/parts/user")
    assert response.status_code == 409
    assert response.json() == {"detail": "Another turn is being submitted; retry truncation after admission completes"}
    cancel.assert_not_awaited()
    truncate.assert_not_awaited()


@pytest.mark.parametrize(
    "error_type,status,detail",
    [
        (
            conversations.RootTurnAuthorityLost,
            409,
            "Timeline ownership changed; reload the conversation and retry truncation",
        ),
        (conversations.RootTurnAuthorityUnavailable, 503, "Timeline ownership is unavailable; retry truncation later"),
    ],
)
def test_truncation_reports_lost_or_unavailable_authority_and_releases_admission(error_type, status, detail):
    client = TestClient(_build_test_app(_test_user))
    part = _make_part(part_id="user", conversation_id="conversation", part_type="user", seq=1, content="Question")
    admission = SimpleNamespace(release=AsyncMock())
    with (
        patch.object(conversation_views, "require_conversation_access", new=AsyncMock()),
        patch.object(
            conversations.ConversationService,
            "get_conversation",
            new=AsyncMock(return_value=_make_conversation(conversation_id="conversation")),
        ),
        patch.object(conversations.ConversationService, "get_conversation_part", new=AsyncMock(return_value=part)),
        patch.object(conversations, "try_acquire_request_lock", new=AsyncMock(return_value=admission)),
        patch.object(conversations, "cancel_active_runs_for_conversation", new=AsyncMock()),
        patch.object(
            root_turn,
            "truncate_from_user_part",
            new=AsyncMock(side_effect=error_type("Internal authority diagnostic")),
        ),
    ):
        response = client.delete("/conversations/conversation/parts/user")
    assert response.status_code == status
    assert response.json() == {"detail": detail}
    admission.release.assert_awaited_once()


def test_list_conversation_titles_reads_the_newest_thousand_with_the_service_signature():
    """Fails if the titles route passes the listing an argument it no longer takes, such as the removed offset."""
    titled = _make_conversation(conversation_id="conv_titled", title="Quarterly plan")
    untitled = _make_conversation(conversation_id="conv_untitled", title="")
    with patch.object(
        conversations.ConversationService, "list_conversations", autospec=True, return_value=[titled, untitled]
    ) as list_mock:
        response = TestClient(_build_test_app(_test_user)).get("/conversations/titles")

    assert response.status_code == 200, response.text
    assert response.json() == {"titles": {"conv_titled": "Quarterly plan", "conv_untitled": "New Conversation"}}
    assert list_mock.await_args.kwargs == {
        "user_id": _test_user().user_id,
        "limit": 1000,
        "exclude_origin_type": conversations.EXPERIMENT_ORIGIN_TYPE,
    }
