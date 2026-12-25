from datetime import datetime, timezone
from decimal import Decimal
import json
from uuid import UUID

import pytest

from agentflow_core.app.conversations import conversation_trace_service
from agentflow_core.database.base import ConversationPartData
from agentflow_core.request_snapshots.llm_request_snapshot_service import RequestSnapshotMetadata
from agentflow_core.streaming.artifact_draft_projection import ArtifactPrivacyContext

pytestmark = pytest.mark.asyncio

_CREATED_AT = datetime(2026, 7, 6, 12, 0, tzinfo=timezone.utc)


def _metadata(usage_event_key: str, *, call_id: str = "call_1", conversation_id: str = "conv_1", **values):
    return RequestSnapshotMetadata(
        **{
            "usage_event_key": usage_event_key,
            "call_id": call_id,
            "conversation_id": conversation_id,
            "created_at": _CREATED_AT,
            "capture_reason": None,
            "history_scope": "conversation",
            "params": {},
            "system_hash": "ab" * 32,
            "tools_hash": None,
            "messages_hash": "cd" * 32,
            "provider_request_hash": None,
            "system_bytes": 2,
            "tools_bytes": None,
            "messages_bytes": 2,
            "provider_request_bytes": None,
            "has_request_messages": True,
            **values,
        }
    )


def _metadata_reader(monkeypatch, *, by_key=None, by_call_id=None, expected_keys=None, expected_call_ids=frozenset()):
    async def read(*, usage_event_keys, call_ids):
        if expected_keys is not None:
            assert set(usage_event_keys) == set(expected_keys)
        assert set(call_ids) == set(expected_call_ids)
        return dict(by_key or {}), dict(by_call_id or {})

    monkeypatch.setattr(conversation_trace_service, "get_request_snapshot_metadata", read)


@pytest.fixture(autouse=True)
def privacy_read_boundary(monkeypatch):
    async def no_private_artifact_rows(_conversation_id):
        return ArtifactPrivacyContext(frozenset(), frozenset(), {}, frozenset())

    # This suite owns joining/formatting. The real privacy read and routes are covered by the PG child-draft flow.
    monkeypatch.setattr(conversation_trace_service, "load_artifact_privacy_context", no_private_artifact_rows)


async def test_conversation_trace_joins_usage_snapshot_phases_and_child_parts(monkeypatch):
    created_at = datetime(2026, 7, 6, 12, 0, tzinfo=timezone.utc)

    async def _usage_events(_conversation_id, **_kwargs):
        return [
            {
                "id": UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"),
                "created_at": created_at.isoformat(),
                "usage_event_key": "usage_1",
                "conversation_id": "conv_1",
                "call_id": "call_1",
                "user_id": UUID("32be4142-f8e0-46c9-8e03-a1326a73d7f7"),
                "provider": "openai",
                "model_name": "gpt-test",
                "input_tokens": 10,
                "output_tokens": 5,
                "total_cost_usd": 0.01,
            }
        ]

    async def _parts(_conversation_id, part_types=None, omit_summarized_tool_output=False, **_kwargs):  # noqa: ARG001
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
                tool_name="open_provider_stream",
                output_data={"result": {"total_cost": 0.01, "input_tokens": 10}},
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

    monkeypatch.setattr(conversation_trace_service, "load_usage_events", _usage_events)
    monkeypatch.setattr(conversation_trace_service.ConversationService, "get_conversation_parts", _parts)
    _metadata_reader(
        monkeypatch,
        by_key={
            "usage_1": _metadata(
                "usage_1",
                params={"temperature": 0},
                capture_reason="verified",
                tools_hash="ef" * 32,
                tools_bytes=40,
                system_bytes=45,
                messages_bytes=45,
            )
        },
        expected_keys={"usage_1"},
    )

    trace = await conversation_trace_service.get_conversation_trace("conv_1")

    assert trace["conversation_id"] == "conv_1"
    assert trace["source"] == "llm_usage_events+llm_request_snapshots+conversation_parts"
    assert trace["call_count"] == 1
    call = trace["calls"][0]
    assert call["request_snapshot_metadata"] == {
        "usage_event_key": "usage_1",
        "call_id": "call_1",
        "created_at": created_at.isoformat(),
        "capture_reason": "verified",
        "history_scope": "conversation",
        "params": {"temperature": 0},
        "system_hash": "ab" * 32,
        "tools_hash": "ef" * 32,
        "messages_hash": "cd" * 32,
        "provider_request_hash": None,
        "system_bytes": 45,
        "tools_bytes": 40,
        "messages_bytes": 45,
        "provider_request_bytes": None,
        "has_request_messages": True,
    }
    assert call["usage"]["id"] == "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
    assert call["usage"]["usage_event_key"] == "usage_1"
    assert call["usage"]["user_id"] == "32be4142-f8e0-46c9-8e03-a1326a73d7f7"
    assert call["phase_timings"][0]["tool_name"] == "open_provider_stream"
    assert call["phase_timings"][0]["output_data"] == {"result": {"input_tokens": 10}}
    assert call["child_parts"][0]["id"] == "tool_1"
    json.dumps(trace)


async def test_conversation_trace_emits_turn_parts_once_for_multiple_usage_events(monkeypatch):
    created_at = datetime(2026, 7, 6, 12, 0, tzinfo=timezone.utc)

    async def _usage_events(_conversation_id, **_kwargs):
        return [
            {
                "id": index,
                "created_at": created_at.isoformat(),
                "usage_event_key": f"usage_{index}",
                "conversation_id": "conv_1",
                "call_id": "agent_call_1",
            }
            for index in (1, 2)
        ]

    async def _parts(_conversation_id, part_types=None, omit_summarized_tool_output=False, **_kwargs):  # noqa: ARG001
        return [
            ConversationPartData(
                id="tool_request_1",
                conversation_id="conv_1",
                part_type="tool_request",
                seq=1,
                call_id="tool_call_1",
                parent_call_id="agent_call_1",
                root_call_id="agent_call_1",
                tool_name="calculator",
            ),
            ConversationPartData(
                id="tool_response_1",
                conversation_id="conv_1",
                part_type="tool_response",
                seq=2,
                call_id="tool_call_1",
                parent_call_id="agent_call_1",
                root_call_id="agent_call_1",
                tool_name="calculator",
            ),
            ConversationPartData(
                id="phase_1",
                conversation_id="conv_1",
                part_type="phase_request",
                seq=3,
                call_id="phase_1",
                parent_call_id="agent_call_1",
                root_call_id="agent_call_1",
                tool_name="open_provider_stream",
            ),
        ]

    monkeypatch.setattr(conversation_trace_service, "load_usage_events", _usage_events)
    monkeypatch.setattr(conversation_trace_service.ConversationService, "get_conversation_parts", _parts)
    _metadata_reader(monkeypatch, expected_keys={"usage_1", "usage_2"})

    trace = await conversation_trace_service.get_conversation_trace("conv_1")

    assert trace["call_count"] == 2
    assert [call["usage_event_key"] for call in trace["calls"]] == ["usage_1", "usage_2"]
    assert [part["id"] for call in trace["calls"] for part in call["child_parts"]] == [
        "tool_request_1",
        "tool_response_1",
    ]
    assert [part["id"] for call in trace["calls"] for part in call["phase_timings"]] == ["phase_1"]


async def test_conversation_trace_omits_snapshot_from_other_conversation(monkeypatch):
    async def _usage_events(_conversation_id, **_kwargs):
        return [{"id": 1, "usage_event_key": "usage_1", "conversation_id": "conv_1", "call_id": "call_1"}]

    async def _parts(_conversation_id, part_types=None, omit_summarized_tool_output=False, **_kwargs):  # noqa: ARG001
        return []

    monkeypatch.setattr(conversation_trace_service, "load_usage_events", _usage_events)
    monkeypatch.setattr(conversation_trace_service.ConversationService, "get_conversation_parts", _parts)
    _metadata_reader(monkeypatch, by_key={"usage_1": _metadata("usage_1", conversation_id="conv_2")})

    trace = await conversation_trace_service.get_conversation_trace("conv_1")

    assert trace["calls"][0]["request_snapshot_metadata"] is None


async def test_conversation_trace_masks_legacy_money_and_preserves_exact_decimal_charges(monkeypatch):
    async def _usage_events(_conversation_id, **_kwargs):
        common = {
            "conversation_id": "conv_1",
            "input_cost_usd": Decimal("0.0000000000000000001"),
            "output_cost_usd": Decimal("0.0000000000000000002"),
            "cached_cost_usd": Decimal("0"),
            "cache_write_cost_usd": Decimal("0"),
            "total_cost_usd": Decimal("0.0000000000000000003"),
            "pricing_version": "provider-rate-card-v1",
            "pricing_basis": {"cost_source": "published_rate"},
            "metadata": {"operation": "chat_completion", "provider_usage": {"cost": "0.0000000003"}},
            "adjustments": [
                {
                    "adjustment_key": "credit-1",
                    "amount_usd": Decimal("-0.0000000000000000001"),
                }
            ],
        }
        return [
            {
                **common,
                "id": 1,
                "usage_event_key": "usage_exact",
                "call_id": "call_exact",
                "accounting_contract_version": 1,
            },
            {
                **common,
                "id": 2,
                "usage_event_key": "usage_legacy",
                "call_id": "call_legacy",
                "accounting_contract_version": 0,
            },
        ]

    async def _parts(_conversation_id, part_types=None, omit_summarized_tool_output=False, **_kwargs):  # noqa: ARG001
        return []

    monkeypatch.setattr(conversation_trace_service, "load_usage_events", _usage_events)
    monkeypatch.setattr(conversation_trace_service.ConversationService, "get_conversation_parts", _parts)
    _metadata_reader(monkeypatch)

    trace = await conversation_trace_service.get_conversation_trace("conv_1")

    exact_usage = trace["calls"][0]["usage"]
    assert exact_usage["total_cost_usd"] == "0.0000000000000000003"
    assert exact_usage["input_cost_usd"] == "0.0000000000000000001"
    assert exact_usage["metadata"]["provider_usage"] == {"cost": "0.0000000003"}
    assert exact_usage["pricing_basis"] == {"cost_source": "published_rate"}
    assert exact_usage["adjustments"] == [{"adjustment_key": "credit-1", "amount_usd": "-0.0000000000000000001"}]

    legacy_usage = trace["calls"][1]["usage"]
    assert legacy_usage["total_cost_usd"] is None
    assert legacy_usage["input_cost_usd"] is None
    assert legacy_usage["output_cost_usd"] is None
    assert legacy_usage["cached_cost_usd"] is None
    assert legacy_usage["cache_write_cost_usd"] is None
    assert legacy_usage["pricing_version"] is None
    assert legacy_usage["pricing_basis"] == {}
    assert legacy_usage["metadata"] == {"operation": "chat_completion"}
    assert legacy_usage["adjustments"] == []


async def test_conversation_trace_joins_each_snapshot_by_usage_event_key(monkeypatch):
    created_at = datetime(2026, 7, 6, 12, 0, tzinfo=timezone.utc)

    async def _usage_events(_conversation_id, **_kwargs):
        return [
            {
                "id": 1,
                "created_at": created_at.isoformat(),
                "usage_event_key": "usage_1",
                "conversation_id": "conv_1",
                "call_id": "call_1",
            },
            {
                "id": 2,
                "created_at": created_at.isoformat(),
                "usage_event_key": "usage_2",
                "conversation_id": "conv_1",
                "call_id": "call_1",
            },
        ]

    async def _parts(_conversation_id, part_types=None, omit_summarized_tool_output=False, **_kwargs):  # noqa: ARG001
        return []

    monkeypatch.setattr(conversation_trace_service, "load_usage_events", _usage_events)
    monkeypatch.setattr(conversation_trace_service.ConversationService, "get_conversation_parts", _parts)
    _metadata_reader(
        monkeypatch,
        by_key={
            "usage_1": _metadata("usage_1", messages_bytes=120),
            "usage_2": _metadata("usage_2", messages_bytes=480),
        },
        expected_keys={"usage_1", "usage_2"},
    )

    trace = await conversation_trace_service.get_conversation_trace("conv_1")

    assert [call["usage_event_key"] for call in trace["calls"]] == ["usage_1", "usage_2"]
    assert [call["request_snapshot_metadata"]["usage_event_key"] for call in trace["calls"]] == ["usage_1", "usage_2"]
    assert [call["request_snapshot_metadata"]["messages_bytes"] for call in trace["calls"]] == [120, 480]


async def test_conversation_trace_emits_execution_parts_once_per_call(monkeypatch):
    async def _usage_events(_conversation_id, **_kwargs):
        return [
            {"id": 1, "usage_event_key": "usage_1", "conversation_id": "conv_1", "call_id": "call_1"},
            {"id": 2, "usage_event_key": "usage_2", "conversation_id": "conv_1", "call_id": "call_1"},
        ]

    async def _parts(_conversation_id, part_types=None, omit_summarized_tool_output=False, **_kwargs):  # noqa: ARG001
        return [
            ConversationPartData(
                id="text_1",
                conversation_id="conv_1",
                part_type="agent_text",
                seq=1,
                call_id="call_1",
                root_call_id="call_1",
                content="The final answer.",
            )
        ]

    monkeypatch.setattr(conversation_trace_service, "load_usage_events", _usage_events)
    monkeypatch.setattr(conversation_trace_service.ConversationService, "get_conversation_parts", _parts)
    _metadata_reader(monkeypatch)

    trace = await conversation_trace_service.get_conversation_trace("conv_1")

    assert [call["usage_event_key"] for call in trace["calls"]] == ["usage_1", "usage_2"]
    assert [part["id"] for part in trace["calls"][0]["child_parts"]] == ["text_1"]
    assert trace["calls"][1]["child_parts"] == []


async def test_conversation_trace_uses_call_id_for_legacy_usage_event(monkeypatch):
    async def _usage_events(_conversation_id, **_kwargs):
        return [{"id": 1, "usage_event_key": None, "conversation_id": "conv_1", "call_id": "call_legacy"}]

    async def _parts(_conversation_id, part_types=None, omit_summarized_tool_output=False, **_kwargs):  # noqa: ARG001
        return []

    monkeypatch.setattr(conversation_trace_service, "load_usage_events", _usage_events)
    monkeypatch.setattr(conversation_trace_service.ConversationService, "get_conversation_parts", _parts)
    _metadata_reader(
        monkeypatch,
        by_call_id={"call_legacy": _metadata("snapshot_legacy", call_id="call_legacy")},
        expected_keys=set(),
        expected_call_ids={"call_legacy"},
    )

    trace = await conversation_trace_service.get_conversation_trace("conv_1")

    assert trace["calls"][0]["request_snapshot_metadata"]["usage_event_key"] == "snapshot_legacy"


async def test_conversation_trace_keeps_nested_phases_attached_to_their_call(monkeypatch):
    """A phase nested inside another phase still reports under its LLM call.

    Phases nest, so an inner phase's ``parent_call_id`` is the enclosing phase
    rather than the call. Bucketing on ``parent_call_id`` alone drops every
    nested phase from the trace — the rows are written but never rendered.
    ``root_call_id`` here is the root agent execution, which issued no LLM call
    of its own, so it cannot stand in as the owner.
    """
    created_at = datetime(2026, 7, 6, 12, 0, tzinfo=timezone.utc)

    async def _usage_events(_conversation_id, **_kwargs):
        return [
            {
                "id": 1,
                "usage_event_key": "usage_1",
                "conversation_id": "conv_1",
                "call_id": "call_1",
            }
        ]

    def _phase_part(part_id: str, call_id: str, parent_call_id: str, name: str) -> ConversationPartData:
        return ConversationPartData(
            id=part_id,
            conversation_id="conv_1",
            part_type="phase_request",
            seq=1,
            call_id=call_id,
            parent_call_id=parent_call_id,
            root_call_id="root_call",
            tool_name=name,
            status="completed",
            started_at=created_at,
            completed_at=created_at,
        )

    async def _parts(_conversation_id, part_types=None, omit_summarized_tool_output=False, **_kwargs):  # noqa: ARG001
        return [
            _phase_part("p1", "call_1:phase:1", "call_1", "build_prompt_and_tools"),
            _phase_part("p2", "call_1:phase:2", "call_1:phase:1", "build_system_messages"),
            _phase_part("p3", "call_1:phase:3", "call_1:phase:2", "resolve_allowed_artifact_types"),
        ]

    monkeypatch.setattr(conversation_trace_service, "load_usage_events", _usage_events)
    monkeypatch.setattr(conversation_trace_service.ConversationService, "get_conversation_parts", _parts)
    _metadata_reader(monkeypatch)

    trace = await conversation_trace_service.get_conversation_trace("conv_1")

    phase_names = [phase["tool_name"] for phase in trace["calls"][0]["phase_timings"]]
    assert phase_names == ["build_prompt_and_tools", "build_system_messages", "resolve_allowed_artifact_types"]


async def test_conversation_trace_drops_phases_from_an_unrelated_call(monkeypatch):
    """The parent walk must not adopt phases belonging to a call we are not rendering."""

    async def _usage_events(_conversation_id, **_kwargs):
        return [{"id": 1, "usage_event_key": "usage_1", "conversation_id": "conv_1", "call_id": "call_1"}]

    async def _parts(_conversation_id, part_types=None, omit_summarized_tool_output=False, **_kwargs):  # noqa: ARG001
        return [
            ConversationPartData(
                id="p1",
                conversation_id="conv_1",
                part_type="phase_request",
                seq=1,
                call_id="other_call:phase:1",
                parent_call_id="other_call",
                root_call_id="other_call",
                tool_name="build_prompt_and_tools",
                status="completed",
            )
        ]

    monkeypatch.setattr(conversation_trace_service, "load_usage_events", _usage_events)
    monkeypatch.setattr(conversation_trace_service.ConversationService, "get_conversation_parts", _parts)
    _metadata_reader(monkeypatch)

    trace = await conversation_trace_service.get_conversation_trace("conv_1")

    assert trace["calls"][0]["phase_timings"] == []
