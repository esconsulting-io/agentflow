from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from agentflow_core.app.endpoints import conversation_inspection, conversations
from agentflow_core.context.turn_input import (
    TURN_INPUT_ENRICHMENT_KEY,
    build_turn_input_artifact,
)
from agentflow_core.conversations import history_rebuilder
from agentflow_core.conversations.history_reads import ConversationHistoryReader
from agentflow_core.database.base import ConversationData, ConversationPartData
from agentflow_core.database.conversation_timeline_store import ConversationTimelineData
from agentflow_core.identity.principal import AuthenticatedPrincipal
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id


@pytest.fixture(autouse=True)
def _isolate_views_history_cache(monkeypatch):
    from agentflow_core.config import settings as config_settings

    monkeypatch.setattr(config_settings.settings, "REDIS_URL", None, raising=False)
    from agentflow_core.streaming.artifact_draft_projection import ArtifactPrivacyContext

    for module in (conversations, conversation_inspection):
        monkeypatch.setattr(
            module,
            "load_artifact_privacy_context",
            AsyncMock(return_value=ArtifactPrivacyContext(frozenset(), frozenset(), {}, frozenset())),
        )
    history_rebuilder.clear_history_cache_for_testing()
    yield
    history_rebuilder.clear_history_cache_for_testing()


def _build_test_app(current_user_dependency):
    app = FastAPI()
    app.include_router(conversations.router)
    app.dependency_overrides[conversations.get_current_principal] = current_user_dependency
    return app


def _test_user() -> AuthenticatedPrincipal:
    return authenticated_principal_fixture(
        user_id=canonical_test_user_id("auth0|user_123"),
        email="user@example.com",
        tenant_name="tenant-a",
        name="Test User",
        token_scopes=["agentflow:conversations:debug"],
    )


def _part(
    *,
    part_type: str,
    seq: int,
    started_at: datetime,
    part_id: str,
    content: str | None = None,
    call_id: str | None = None,
    parent_call_id: str | None = None,
    root_call_id: str | None = None,
    tool_name: str | None = None,
    status: str | None = None,
    input_data: dict | None = None,
    output_data: dict | None = None,
    enrichment_data: dict | None = None,
    completed_at: datetime | None = None,
) -> ConversationPartData:
    return ConversationPartData(
        id=part_id,
        conversation_id="conv_consistency",
        part_type=part_type,
        seq=seq,
        content=content,
        call_id=call_id,
        parent_call_id=parent_call_id,
        root_call_id=root_call_id,
        tool_name=tool_name,
        status=status,
        input_data=input_data,
        output_data=output_data,
        enrichment_data=enrichment_data,
        started_at=started_at,
        completed_at=completed_at,
    )


def _metric(call_id: str):
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    return SimpleNamespace(
        id=f"m_{call_id}",
        call_id=call_id,
        conversation_id="conv_consistency",
        total_cost=0.1,
        duration_ms=1200,
        timestamp=now,
        custom_metrics={
            "primary_model": "openai/gpt-5.4",
            "primary_total_tokens": 123,
            "primary_context_window_size": 128000,
            "primary_context_usage_percentage": 0.7,
        },
    )


def test_timeline_and_llm_format_preserve_same_turn_causality():
    app = _build_test_app(_test_user)
    client = TestClient(app)

    base_ts = datetime.now(timezone.utc).replace(tzinfo=None)
    parts = [
        _part(
            part_type="user",
            seq=0,
            part_id="u1",
            content="Please list files",
            started_at=base_ts + timedelta(milliseconds=0),
        ),
        _part(
            part_type="agent_text",
            seq=2,
            part_id="a1_pre",
            content="I will list files.",
            call_id="a1",
            started_at=base_ts + timedelta(milliseconds=2),
        ),
        _part(
            part_type="tool_request",
            seq=25,
            part_id="t1",
            call_id="t1",
            parent_call_id="a1",
            root_call_id="a1",
            tool_name="list_directory",
            status="completed",
            input_data={"directory": "/tmp"},
            started_at=base_ts + timedelta(milliseconds=25),
        ),
        _part(
            part_type="tool_response",
            seq=26,
            part_id="t1__response",
            call_id="t1",
            parent_call_id="a1",
            root_call_id="a1",
            tool_name="list_directory",
            status="completed",
            output_data={"result": "README.md"},
            started_at=base_ts + timedelta(milliseconds=26),
            completed_at=base_ts + timedelta(milliseconds=26),
        ),
        _part(
            part_type="agent_text",
            seq=28,
            part_id="a1_post",
            content="Done listing.",
            call_id="a1",
            started_at=base_ts + timedelta(milliseconds=28),
        ),
        _part(
            part_type="user",
            seq=65536,
            part_id="u2",
            content="What did you find?",
            started_at=base_ts + timedelta(milliseconds=65536),
        ),
        _part(
            part_type="agent_text",
            seq=65538,
            part_id="a2",
            content="Found README.md.",
            call_id="a2",
            started_at=base_ts + timedelta(milliseconds=65538),
        ),
    ]

    conv = ConversationData(
        id="conv_consistency",
        origin_type="user_chat",
        title="Consistency Test",
        agent_id="agent_test",
        created_at=base_ts,
        updated_at=base_ts,
        metadata={},
    )

    class _FakeDB:
        async def get_conversation_metrics(self, _conversation_id: str, *, call_ids=None):
            return [_metric("a1"), _metric("a2")]

        async def get_conversation_timeline_data(
            self,
            _conversation_id: str,
            *,
            user_id: str,
            run_limit: int,
            require_user_grant: bool,
            scope_partition_key: str | None,
        ):
            return ConversationTimelineData(
                conversation=conv,
                metrics=await self.get_conversation_metrics(_conversation_id),
                attachments=[],
                parts=parts,
                markers=[],
                runs=[],
            )

    get_parts_mock = AsyncMock(return_value=parts)

    with (
        patch.object(
            conversations.ConversationService,
            "get_conversation",
            new=AsyncMock(return_value=conv),
        ),
        patch.object(
            ConversationHistoryReader,
            "get_conversation_parts",
            new=get_parts_mock,
        ),
        patch.object(
            conversations.ConversationService,
            "get_attention_status",
            new=AsyncMock(return_value=None),
        ),
        patch.object(conversation_inspection, "require_conversation_access", new=AsyncMock(return_value=None)),
        patch.object(
            conversations,
            "require_conversation_access",
            new=AsyncMock(return_value=None),
        ),
        patch.object(conversations, "ConversationTimelineStore", side_effect=lambda db: db),
        patch.object(
            conversations,
            "get_database",
            new=AsyncMock(return_value=_FakeDB()),
        ),
    ):
        timeline_resp = client.get("/conversations/conv_consistency/timeline")
        llm_resp = client.get("/conversations/conv_consistency/llm-format")

    assert timeline_resp.status_code == 200
    assert llm_resp.status_code == 200

    timeline_messages = timeline_resp.json()["messages"]
    llm_messages = llm_resp.json()["final_state"]["messages"]

    # Invariant 1: user turns are identical across both views.
    timeline_user_texts = [m["content"] for m in timeline_messages if m["role"] == "user"]
    llm_user_texts = [m["content"] for m in llm_messages if m["role"] == "user"]
    assert timeline_user_texts == [
        "Please list files",
        "What did you find?",
    ]
    assert [text.rsplit("</turn_context>\n\n", maxsplit=1)[-1] for text in llm_user_texts] == timeline_user_texts
    assert all("<turn_context>" in text for text in llm_user_texts)

    # Invariant 2: llm-format preserves assistant->tool->assistant causality.
    llm_roles = [m["role"] for m in llm_messages]
    assert llm_roles == ["user", "assistant", "tool", "assistant", "user", "assistant"]
    tool_index = llm_roles.index("tool")
    assert llm_roles[tool_index - 1] == "assistant"
    assert llm_roles[tool_index + 1] == "assistant"
    assert llm_messages[tool_index - 1].get("tool_calls")
    assert llm_messages[tool_index - 1]["tool_calls"][0]["id"] == "t1"

    # Invariant 3: timeline combines same-turn assistant text around tool output.
    timeline_assistants = [m for m in timeline_messages if m["role"] == "assistant"]
    assert len(timeline_assistants) == 2
    assert "I will list files." in timeline_assistants[0]["content"]
    assert "Done listing." in timeline_assistants[0]["content"]
    assert timeline_assistants[1]["content"] == llm_messages[-1]["content"]

    # Invariant 4: timeline unifiedEvents keep tool start/end ordering.
    first_turn_events = timeline_assistants[0].get("unifiedEvents") or []
    tool_start_idx = next(
        i for i, e in enumerate(first_turn_events) if e.get("type") == "start" and e.get("call_type") == "tool"
    )
    tool_end_idx = next(
        i for i, e in enumerate(first_turn_events) if e.get("type") == "end" and e.get("call_type") == "tool"
    )
    assert tool_start_idx < tool_end_idx

    assert len(get_parts_mock.await_args_list) == 2
    assert all(call.kwargs.get("limit") is None for call in get_parts_mock.await_args_list)


def test_timeline_keeps_raw_user_text_while_llm_format_uses_persisted_turn_input():
    app = _build_test_app(_test_user)
    client = TestClient(app)

    base_ts = datetime.now(timezone.utc).replace(tzinfo=None)
    enriched_user_input = (
        "<turn_context>\n"
        '<attached_document name="Accounts">\n'
        '<result index="1">Adams Group summary</result>\n'
        "</attached_document>\n"
        "</turn_context>\n\n"
        "What about Adams Group?"
    )
    parts = [
        _part(
            part_type="user",
            seq=0,
            part_id="u1",
            content="What about Adams Group?",
            enrichment_data={
                TURN_INPUT_ENRICHMENT_KEY: build_turn_input_artifact(enriched_user_input),
            },
            started_at=base_ts,
        ),
        _part(
            part_type="agent_text",
            seq=1,
            part_id="a1",
            content="Adams Group looks healthy.",
            call_id="a1",
            started_at=base_ts + timedelta(milliseconds=1),
        ),
    ]
    conv = ConversationData(
        id="conv_consistency",
        origin_type="user_chat",
        title="Consistency Test",
        agent_id="agent_test",
        created_at=base_ts,
        updated_at=base_ts,
        metadata={},
    )

    class _FakeDB:
        async def get_conversation_metrics(self, _conversation_id: str, *, call_ids=None):
            return [_metric("a1")]

        async def get_conversation_timeline_data(
            self,
            _conversation_id: str,
            *,
            user_id: str,
            run_limit: int,
            require_user_grant: bool,
            scope_partition_key: str | None,
        ):
            return ConversationTimelineData(
                conversation=conv,
                metrics=await self.get_conversation_metrics(_conversation_id),
                attachments=[],
                parts=parts,
                markers=[],
                runs=[],
            )

    with (
        patch.object(
            conversations.ConversationService,
            "get_conversation",
            new=AsyncMock(return_value=conv),
        ),
        patch.object(
            ConversationHistoryReader,
            "get_conversation_parts",
            new=AsyncMock(return_value=parts),
        ),
        patch.object(
            conversations.ConversationService,
            "get_attention_status",
            new=AsyncMock(return_value=None),
        ),
        patch.object(conversation_inspection, "require_conversation_access", new=AsyncMock(return_value=None)),
        patch.object(
            conversations,
            "require_conversation_access",
            new=AsyncMock(return_value=None),
        ),
        patch.object(conversations, "ConversationTimelineStore", side_effect=lambda db: db),
        patch.object(
            conversations,
            "get_database",
            new=AsyncMock(return_value=_FakeDB()),
        ),
    ):
        timeline_resp = client.get("/conversations/conv_consistency/timeline")
        llm_resp = client.get("/conversations/conv_consistency/llm-format")

    assert timeline_resp.status_code == 200
    assert llm_resp.status_code == 200

    timeline_messages = timeline_resp.json()["messages"]
    llm_messages = llm_resp.json()["final_state"]["messages"]
    raw_parts = llm_resp.json()["raw_parts"]

    assert timeline_messages[0]["role"] == "user"
    assert timeline_messages[0]["content"] == "What about Adams Group?"
    assert llm_messages[0]["role"] == "user"
    assert llm_messages[0]["content"].endswith(enriched_user_input)
    assert "<turn_context>" in llm_messages[0]["content"]
    assert raw_parts[0]["enrichment_data"][TURN_INPUT_ENRICHMENT_KEY] == build_turn_input_artifact(enriched_user_input)
