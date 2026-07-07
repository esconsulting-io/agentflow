from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from framework.database.base import ConversationPartData
from framework.services import conversation_trace_service
from framework.services.llm_request_snapshot_service import RequestSnapshot

pytestmark = pytest.mark.asyncio


async def test_conversation_trace_joins_usage_snapshot_phases_and_child_parts(monkeypatch):
    created_at = datetime(2026, 7, 6, 12, 0, tzinfo=timezone.utc)

    async def _usage_events(_conversation_id):
        return [
            {
                "id": 1,
                "created_at": created_at.isoformat(),
                "usage_event_key": "usage_1",
                "conversation_id": "conv_1",
                "call_id": "call_1",
                "provider": "openai",
                "model_name": "gpt-test",
                "input_tokens": 10,
                "output_tokens": 5,
                "total_cost_usd": 0.01,
            }
        ]

    async def _parts(_conversation_id, part_types=None):
        assert part_types == conversation_trace_service._TRACE_VIEW_PART_TYPES
        return [
            ConversationPartData(
                id="phase_1",
                conversation_id="conv_1",
                part_type="phase_request",
                seq=1,
                call_id="phase_1",
                parent_call_id="call_1",
                root_call_id="call_1",
                tool_name="build_model_request",
                input_data={"stage": "build"},
                status="completed",
                started_at=created_at,
                completed_at=created_at,
                duration_ms=12,
            ),
            ConversationPartData(
                id="tool_1",
                conversation_id="conv_1",
                part_type="tool_request",
                seq=3,
                call_id="tool_call_1",
                parent_call_id="call_1",
                root_call_id="call_1",
                tool_name="search",
                input_data={"q": "renewal"},
                status="completed",
            ),
        ]

    async def _snapshots(call_ids):
        assert set(call_ids) == {"call_1"}
        return {
            "call_1": RequestSnapshot(
                usage_event_key="usage_1",
                call_id="call_1",
                conversation_id="conv_1",
                created_at=created_at,
                params={"temperature": 0},
                system_hash="abc",
                tools_hash="def",
                system=[{"role": "system", "content": "Be useful"}],
                tools=[{"type": "function", "function": {"name": "search"}}],
                messages_hash="123",
                reconstructed_messages=[{"role": "system", "content": "Be useful"}],
                reconstructed_messages_hash="123",
                messages_hash_matches=True,
            )
        }

    monkeypatch.setattr(conversation_trace_service, "_load_usage_events", _usage_events)
    monkeypatch.setattr(conversation_trace_service.ConversationService, "get_conversation_parts", _parts)
    monkeypatch.setattr(conversation_trace_service, "get_request_snapshots", _snapshots)

    trace = await conversation_trace_service.get_conversation_trace("conv_1")

    assert trace["conversation_id"] == "conv_1"
    assert trace["call_count"] == 1
    call = trace["calls"][0]
    assert call["request_snapshot"]["system"] == [{"role": "system", "content": "Be useful"}]
    assert call["request_snapshot"]["tools"][0]["function"]["name"] == "search"
    assert call["usage"]["usage_event_key"] == "usage_1"
    assert call["phase_timings"][0]["tool_name"] == "build_model_request"
    assert call["child_parts"][0]["id"] == "tool_1"


async def test_conversation_trace_omits_snapshot_from_other_conversation(monkeypatch):
    async def _usage_events(_conversation_id):
        return [{"id": 1, "usage_event_key": "usage_1", "conversation_id": "conv_1", "call_id": "call_1"}]

    async def _parts(_conversation_id, part_types=None):
        return []

    async def _snapshots(_call_ids):
        return {"call_1": SimpleNamespace(conversation_id="conv_2")}

    monkeypatch.setattr(conversation_trace_service, "_load_usage_events", _usage_events)
    monkeypatch.setattr(conversation_trace_service.ConversationService, "get_conversation_parts", _parts)
    monkeypatch.setattr(conversation_trace_service, "get_request_snapshots", _snapshots)

    trace = await conversation_trace_service.get_conversation_trace("conv_1")

    assert trace["calls"][0]["request_snapshot"] is None
