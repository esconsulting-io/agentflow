"""Unit tests for ``framework.services.execution_service.ExecutionService``.

The service is a thin orchestration layer over ``DatabaseInterface`` —
these tests mock the DB surface and pin each public method's behavior:
what it persists, what it reads, and (for ``complete_execution_part``)
that it delegates to the atomic helper rather than racing the request
and response writes across multiple sessions.
"""

from datetime import datetime, timezone
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy.exc import IntegrityError

from framework.database.base import (
    AGENT_REASONING_PART_TYPE,
    AGENT_TEXT_PART_TYPE,
    ConversationPartData,
    ExecutionMetricData,
)
from framework.models.enums import ExecutionType
from framework.models.executable import ExecutionMetrics
from framework.services.execution_contract import build_execution_part_id
from framework.services.execution_service import ExecutionService

pytestmark = pytest.mark.unit


# ---------------------------------------------------------------------------
# Shared fixtures / helpers
# ---------------------------------------------------------------------------


def _make_metrics(
    *,
    total_tokens: int = 100,
    input_tokens: int = 60,
    output_tokens: int = 40,
    total_cost: float = 0.01,
    llm_calls: int = 1,
    duration: float = 1.5,
    custom: dict | None = None,
) -> ExecutionMetrics:
    return ExecutionMetrics(
        duration=duration,
        success=True,
        total_tokens=total_tokens,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        total_cost=total_cost,
        llm_calls=llm_calls,
        models_used=["openai/gpt-5.1-mini"],
        custom_metrics=custom or {},
    )


class _UniqueSeqViolation(Exception):
    pgcode = "23505"
    constraint_name = "idx_cp_conversation_seq"


class _NoopAsyncContext:
    async def __aenter__(self):
        return None

    async def __aexit__(self, exc_type, exc, tb):
        return False


class _FakeSession:
    def __init__(self) -> None:
        self.committed = False
        self.rolled_back = False

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    def begin_nested(self) -> _NoopAsyncContext:
        return _NoopAsyncContext()

    async def commit(self) -> None:
        self.committed = True

    async def rollback(self) -> None:
        self.rolled_back = True


class _SessionFactory:
    def __init__(self) -> None:
        self.session = _FakeSession()

    def __call__(self) -> _FakeSession:
        return self.session


def _seq_collision_error() -> IntegrityError:
    return IntegrityError(statement="INSERT ...", params=None, orig=_UniqueSeqViolation())


@pytest.fixture
def mock_db():
    """Return a fresh AsyncMock standing in for ``DatabaseInterface``."""
    db = AsyncMock()
    db.async_session_factory = _SessionFactory()
    notify = AsyncMock()
    db.notify_conversation_stream_changed = notify
    with (
        patch("framework.services.execution_service.get_database", new=AsyncMock(return_value=db)),
        patch("framework.services.execution_service.notify_conversation_stream_changed", new=notify),
    ):
        yield db


# ---------------------------------------------------------------------------
# log_execution_metrics
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_log_execution_metrics_tool_forwards_to_db(mock_db):
    mock_db.create_execution_metric.return_value = "persisted"

    result = await ExecutionService.log_execution_metrics(
        call_id="call_1",
        conversation_id="conv_1",
        execution_type=ExecutionType.TOOL,
        metrics=_make_metrics(),
    )

    assert result == "persisted"
    mock_db.create_execution_metric.assert_awaited_once()
    persisted: ExecutionMetricData = mock_db.create_execution_metric.call_args.args[0]
    assert persisted.call_id == "call_1"
    assert persisted.conversation_id == "conv_1"
    assert persisted.execution_type == ExecutionType.TOOL
    assert persisted.total_tokens == 100
    # duration is seconds on ExecutionMetrics; persisted as ms on the row.
    assert persisted.duration_ms == 1500


@pytest.mark.asyncio
async def test_log_execution_metrics_agent_warns_on_missing_primaries(mock_db, caplog):
    # Agent rows must carry primary_* custom metrics for downstream dashboards.
    # Missing ones log a warning but still persist.
    import logging

    class _ListHandler(logging.Handler):
        def __init__(self):
            super().__init__(level=logging.WARNING)
            self.records = []

        def emit(self, record):
            self.records.append(record)

    handler = _ListHandler()
    target = logging.getLogger("agent_framework")
    prior_level = target.level
    target.addHandler(handler)
    target.setLevel(logging.WARNING)
    try:
        mock_db.create_execution_metric.return_value = None
        await ExecutionService.log_execution_metrics(
            call_id="call_1",
            conversation_id="conv_1",
            execution_type=ExecutionType.AGENT,
            metrics=_make_metrics(custom={"primary_model": "gpt-5.1-mini"}),
        )

        mock_db.create_execution_metric.assert_awaited_once()
        assert any("Missing primary custom metrics" in rec.getMessage() for rec in handler.records)
    finally:
        target.removeHandler(handler)
        target.setLevel(prior_level)


@pytest.mark.asyncio
async def test_log_execution_metrics_handles_zero_duration(mock_db):
    mock_db.create_execution_metric.return_value = None
    await ExecutionService.log_execution_metrics(
        call_id="c",
        conversation_id="cv",
        execution_type=ExecutionType.TOOL,
        metrics=_make_metrics(duration=0.0),
    )
    persisted: ExecutionMetricData = mock_db.create_execution_metric.call_args.args[0]
    # Falsy duration → duration_ms is None, not 0 — differentiates "unmeasured"
    # from "genuinely instant".
    assert persisted.duration_ms is None


# ---------------------------------------------------------------------------
# get_* read methods — plain delegations
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_execution_metrics_delegates(mock_db):
    mock_db.get_execution_metrics.return_value = ["m1"]
    assert await ExecutionService.get_execution_metrics("call_1") == ["m1"]
    mock_db.get_execution_metrics.assert_awaited_once_with("call_1")


@pytest.mark.asyncio
async def test_get_conversation_metrics_delegates(mock_db):
    mock_db.get_conversation_metrics.return_value = ["m1", "m2"]
    assert await ExecutionService.get_conversation_metrics("conv_1") == ["m1", "m2"]
    mock_db.get_conversation_metrics.assert_awaited_once_with("conv_1")


@pytest.mark.asyncio
async def test_get_conversation_metrics_summary_delegates(mock_db):
    mock_db.get_metrics_summary.return_value = {"total": 5}
    assert await ExecutionService.get_conversation_metrics_summary("conv_1") == {"total": 5}
    mock_db.get_metrics_summary.assert_awaited_once_with("conv_1")


# ---------------------------------------------------------------------------
# start_execution_part
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_start_execution_part_persists_request_row(mock_db):
    async def _echo(part):
        return part

    mock_db.create_conversation_part.side_effect = _echo

    await ExecutionService.start_execution_part(
        call_id="call_1",
        conversation_id="conv_1",
        tool_name="send_email",
        part_type="tool_request",
        input_data={"to": "a@b.com"},
        parent_call_id="parent_1",
        root_call_id="root_1",
        display_metadata={"icon": "mail"},
        seq=7,
    )

    mock_db.create_conversation_part.assert_awaited_once()
    part: ConversationPartData = mock_db.create_conversation_part.call_args.args[0]
    assert part.id == build_execution_part_id("conv_1", "call_1")
    assert part.call_id == "call_1"
    assert part.part_type == "tool_request"
    assert part.input_data == {"to": "a@b.com"}
    assert part.tool_name == "send_email"
    assert part.seq == 7
    assert part.status == "running"  # default when not supplied
    assert part.display_metadata == {"icon": "mail"}


@pytest.mark.asyncio
async def test_start_execution_part_defaults_root_call_id_to_call_id(mock_db):
    async def _echo(part):
        return part

    mock_db.create_conversation_part.side_effect = _echo

    # No root_call_id supplied — helper uses call_id so downstream scope
    # resolution can always rely on a non-None root.
    await ExecutionService.start_execution_part(
        call_id="call_xyz",
        conversation_id="conv_1",
        tool_name="calc",
        part_type="tool_request",
        input_data={},
        seq=1,
    )

    part = mock_db.create_conversation_part.call_args.args[0]
    assert part.root_call_id == "call_xyz"


@pytest.mark.asyncio
async def test_start_execution_part_rejects_response_part_types(mock_db):
    # Guard: only request part_types can start an execution.
    with pytest.raises(ValueError, match="Unsupported execution request part_type"):
        await ExecutionService.start_execution_part(
            call_id="call_1",
            conversation_id="conv_1",
            tool_name="calc",
            part_type="tool_response",  # wrong direction
            input_data={},
            seq=1,
        )
    mock_db.create_conversation_part.assert_not_called()


@pytest.mark.asyncio
async def test_start_execution_part_rejects_invalid_status(mock_db):
    with pytest.raises(ValueError, match="Unsupported execution status"):
        await ExecutionService.start_execution_part(
            call_id="call_1",
            conversation_id="conv_1",
            tool_name="calc",
            part_type="tool_request",
            input_data={},
            seq=1,
            status="processing",
        )
    mock_db.create_conversation_part.assert_not_called()


@pytest.mark.asyncio
async def test_start_execution_part_rejects_terminal_status(mock_db):
    with pytest.raises(ValueError, match="requires a pending status"):
        await ExecutionService.start_execution_part(
            call_id="call_1",
            conversation_id="conv_1",
            tool_name="calc",
            part_type="tool_request",
            input_data={},
            seq=1,
            status="completed",
        )
    mock_db.create_conversation_part.assert_not_called()


# ---------------------------------------------------------------------------
# update_execution_part_status
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_update_execution_part_status_touches_parent_conversation(mock_db):
    await ExecutionService.update_execution_part_status("call_1", "running")

    mock_db.update_conversation_part.assert_awaited_once_with(
        "call_1",
        {"status": "running"},
        bump_conversation_activity=True,
    )


# ---------------------------------------------------------------------------
# complete_execution_part
# ---------------------------------------------------------------------------


def _fake_request_part(part_id: str = "call_1") -> ConversationPartData:
    return ConversationPartData(
        id=part_id,
        conversation_id="conv_1",
        part_type="tool_request",
        seq=5,
        call_id=part_id,
        parent_call_id="parent_1",
        root_call_id="root_1",
        tool_name="calc",
        status="running",
        started_at=None,
    )


@pytest.mark.asyncio
async def test_complete_execution_part_returns_none_when_request_missing(mock_db):
    mock_db.complete_execution_part_atomic.return_value = None

    result = await ExecutionService.complete_execution_part("call_missing", output_data={"v": 1})

    assert result is None
    mock_db.get_parts_by_call_id.assert_not_called()
    mock_db.complete_execution_part_atomic.assert_awaited_once()


@pytest.mark.asyncio
async def test_complete_execution_part_propagates_atomic_validation_errors(mock_db):
    mock_db.complete_execution_part_atomic.side_effect = ValueError(
        "Execution completion requires a request row, got part_type='tool_response'"
    )

    with pytest.raises(ValueError, match="Execution completion requires a request row"):
        await ExecutionService.complete_execution_part("call_1", output_data={})
    mock_db.get_parts_by_call_id.assert_not_called()


@pytest.mark.asyncio
async def test_complete_execution_part_rejects_non_terminal_status(mock_db):
    with pytest.raises(ValueError, match="requires a terminal status"):
        await ExecutionService.complete_execution_part("call_1", output_data={}, status="running")
    mock_db.get_parts_by_call_id.assert_not_called()
    mock_db.complete_execution_part_atomic.assert_not_called()


@pytest.mark.asyncio
async def test_complete_execution_part_rejects_non_integer_seq(mock_db):
    with pytest.raises(ValueError, match="seq must be an int"):
        await ExecutionService.complete_execution_part("call_1", output_data={}, seq=True)
    mock_db.get_parts_by_call_id.assert_not_called()
    mock_db.complete_execution_part_atomic.assert_not_called()


@pytest.mark.asyncio
async def test_complete_execution_part_delegates_to_atomic_helper(mock_db):
    mock_db.complete_execution_part_atomic.return_value = "persisted"

    result = await ExecutionService.complete_execution_part(
        "call_1",
        output_data={"answer": 42},
        status="completed",
        seq=10,
        extra_metadata={"cached": True},
    )

    assert result == "persisted"
    mock_db.complete_execution_part_atomic.assert_awaited_once()
    kwargs = mock_db.complete_execution_part_atomic.call_args.kwargs
    assert kwargs["request_part_id"] == "call_1"
    assert kwargs["response_part_id"] == "call_1__response"
    assert kwargs["request_updates"]["status"] == "completed"
    assert kwargs["response_updates"]["output_data"] == {"answer": 42}
    assert kwargs["response_updates"]["extra_metadata"] == {"cached": True}
    assert kwargs["response_updates"]["seq"] == 10
    assert "response_part_template" not in kwargs
    mock_db.get_parts_by_call_id.assert_not_called()


@pytest.mark.asyncio
async def test_complete_execution_part_leaves_default_seq_to_atomic_helper(mock_db):
    mock_db.complete_execution_part_atomic.return_value = None

    await ExecutionService.complete_execution_part("call_1", output_data={})

    kwargs = mock_db.complete_execution_part_atomic.call_args.kwargs
    assert "seq" not in kwargs["response_updates"]
    mock_db.get_parts_by_call_id.assert_not_called()


@pytest.mark.asyncio
async def test_complete_execution_part_omits_extra_metadata_when_unset(mock_db):
    mock_db.complete_execution_part_atomic.return_value = None

    await ExecutionService.complete_execution_part("call_1", output_data={})

    # When the caller doesn't supply extra_metadata, we must not overwrite
    # any existing extra_metadata on the response row.
    assert "extra_metadata" not in mock_db.complete_execution_part_atomic.call_args.kwargs["response_updates"]


@pytest.mark.asyncio
async def test_complete_execution_part_recovers_supplied_seq_collision(mock_db):
    mock_db.complete_execution_part_atomic = AsyncMock(side_effect=[_seq_collision_error(), "persisted"])

    result = await ExecutionService.complete_execution_part(
        "call_1",
        output_data={"answer": 42},
        status="completed",
        seq=10,
        extra_metadata={"cached": True},
    )

    assert result == "persisted"
    assert mock_db.complete_execution_part_atomic.await_count == 2
    first_call, second_call = mock_db.complete_execution_part_atomic.await_args_list
    assert first_call.kwargs["response_updates"]["seq"] == 10
    assert "seq" not in second_call.kwargs["response_updates"]
    assert second_call.kwargs["response_updates"]["output_data"] == {"answer": 42}
    assert second_call.kwargs["response_updates"]["extra_metadata"] == {"cached": True}


# ---------------------------------------------------------------------------
# record_agent_text_segment
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_record_agent_text_segment_generates_part_id_when_missing(mock_db):
    async def _echo(part):
        return part

    mock_db.create_conversation_part.side_effect = _echo

    result = await ExecutionService.record_agent_text_segment(
        conversation_id="conv_1",
        call_id="call_1",
        parent_call_id=None,
        root_call_id="root_1",
        content="hello world",
        seq=3,
    )

    assert result.id.startswith("seg_")
    assert result.part_type == AGENT_TEXT_PART_TYPE
    assert result.content == "hello world"
    assert result.seq == 3


@pytest.mark.asyncio
async def test_record_agent_text_segment_uses_supplied_part_id(mock_db):
    async def _echo(part):
        return part

    mock_db.create_conversation_part.side_effect = _echo

    result = await ExecutionService.record_agent_text_segment(
        conversation_id="conv_1",
        call_id="call_1",
        parent_call_id=None,
        root_call_id=None,
        content="note",
        seq=0,
        part_id="fixed_part_id",
        status="completed",
        extra_metadata={"origin": "test"},
    )

    assert result.id == "fixed_part_id"
    assert result.status == "completed"
    assert result.display_metadata["display_name"] == "Text output"
    assert result.display_metadata["content_type"] == "text"
    assert result.extra_metadata == {
        "origin": "test",
        "trace_transcript": True,
        "trace_phase_name": "text_output",
    }


@pytest.mark.asyncio
async def test_record_agent_text_segment_recovers_stale_seq_by_reserving_db_seq(mock_db):
    created_parts: list[ConversationPartData] = []

    async def _create(part: ConversationPartData):
        created_parts.append(part)
        if len(created_parts) == 1:
            raise _seq_collision_error()
        return part

    mock_db.create_conversation_part.side_effect = _create
    mock_db.get_conversation_part.return_value = None
    mock_db.reserve_conversation_part_seq_block.return_value = 42

    result = await ExecutionService.record_agent_text_segment(
        conversation_id="conv_1",
        call_id="call_1",
        parent_call_id=None,
        root_call_id="root_1",
        content="hello world",
        seq=3,
        part_id="seg_fixed",
    )

    assert [part.seq for part in created_parts] == [3, 42]
    assert result.seq == 42
    mock_db.get_conversation_part.assert_awaited_once_with("seg_fixed")
    mock_db.reserve_conversation_part_seq_block.assert_awaited_once_with("conv_1", block_size=1)


@pytest.mark.asyncio
async def test_record_agent_text_segment_treats_matching_seq_collision_as_idempotent(mock_db):
    existing = ConversationPartData(
        id="seg_fixed",
        conversation_id="conv_1",
        part_type=AGENT_TEXT_PART_TYPE,
        seq=3,
        content="hello world",
    )
    mock_db.create_conversation_part.side_effect = _seq_collision_error()
    mock_db.get_conversation_part.return_value = existing

    result = await ExecutionService.record_agent_text_segment(
        conversation_id="conv_1",
        call_id="call_1",
        parent_call_id=None,
        root_call_id="root_1",
        content="hello world",
        seq=3,
        part_id="seg_fixed",
    )

    assert result == existing
    mock_db.reserve_conversation_part_seq_block.assert_not_called()


@pytest.mark.asyncio
async def test_record_agent_text_segment_rejects_string_started_at(mock_db):
    with pytest.raises(ValueError, match="started_at must be a datetime"):
        await ExecutionService.record_agent_text_segment(
            conversation_id="conv_1",
            call_id="call_1",
            parent_call_id=None,
            root_call_id=None,
            content="note",
            seq=0,
            started_at="2026-04-26T12:00:00",  # type: ignore[arg-type]
        )
    mock_db.create_conversation_part.assert_not_called()


@pytest.mark.asyncio
async def test_record_agent_reasoning_segment_persists_with_completed_timestamp(mock_db):
    async def _echo(part):
        return part

    mock_db.create_conversation_part.side_effect = _echo
    started_at = datetime(2026, 4, 26, 12, 0, tzinfo=timezone.utc)
    completed_at = datetime(2026, 4, 26, 12, 0, 1, tzinfo=timezone.utc)

    result = await ExecutionService.record_agent_reasoning_segment(
        conversation_id="conv_1",
        call_id="call_1",
        parent_call_id=None,
        root_call_id="call_1",
        content="Reasoning summary.",
        seq=2,
        extra_metadata={"show_in_timeline": False},
        part_id="reasoning_1",
        started_at=started_at,
        completed_at=completed_at,
    )

    assert result.id == "reasoning_1"
    assert result.part_type == AGENT_REASONING_PART_TYPE
    assert result.content == "Reasoning summary."
    assert result.display_metadata["display_name"] == "Reasoning output"
    assert result.display_metadata["content_type"] == "reasoning"
    assert result.extra_metadata == {
        "show_in_timeline": False,
        "trace_transcript": True,
        "trace_phase_name": "reasoning_output",
    }
    assert result.started_at == started_at.replace(tzinfo=None)
    assert result.completed_at == completed_at.replace(tzinfo=None)


@pytest.mark.asyncio
async def test_record_agent_reasoning_segment_allows_missing_completed_timestamp(mock_db):
    async def _echo(part):
        return part

    mock_db.create_conversation_part.side_effect = _echo
    started_at = datetime(2026, 4, 26, 12, 5, tzinfo=timezone.utc)

    result = await ExecutionService.record_agent_reasoning_segment(
        conversation_id="conv_1",
        call_id="call_1",
        parent_call_id=None,
        root_call_id="call_1",
        content="Reasoning summary.",
        seq=2,
        part_id="reasoning_2",
        started_at=started_at,
    )

    assert result.part_type == AGENT_REASONING_PART_TYPE
    assert result.started_at == started_at.replace(tzinfo=None)
    assert result.completed_at is None


@pytest.mark.asyncio
async def test_begin_assistant_message_state_creates_streaming_agent_part(mock_db):
    async def _echo(part):
        return part

    mock_db.create_conversation_part.side_effect = _echo

    result = await ExecutionService.begin_assistant_message_state(
        conversation_id="conv_1",
        call_id="call_1",
        parent_call_id=None,
        root_call_id="call_1",
        seq=7,
        part_id="msg_message_1",
        content="hello",
    )

    assert result.id == "msg_message_1"
    assert result.part_type == AGENT_TEXT_PART_TYPE
    assert result.content == "hello"
    assert result.status == "streaming"
    assert result.display_metadata["display_name"] == "Text output"
    assert result.extra_metadata["stream_state"] == "streaming"
    assert result.extra_metadata["partial"] is True
    assert result.extra_metadata["trace_transcript"] is True
    assert result.extra_metadata["trace_phase_name"] == "text_output"


@pytest.mark.asyncio
async def test_checkpoint_assistant_message_state_marks_failed_partial(mock_db):
    mock_db.update_conversation_part.return_value = ConversationPartData(
        id="msg_1",
        conversation_id="conv_1",
        part_type=AGENT_TEXT_PART_TYPE,
        seq=7,
        content="partial",
        status="failed_partial",
        error_info={"error_type": "TimeoutError", "error_message": "timed out"},
        extra_metadata={
            "content_type": "text",
            "stream_state": "failed_partial",
            "partial": True,
            "is_error": True,
            "error_type": "TimeoutError",
            "error_message": "timed out",
        },
    )

    await ExecutionService.checkpoint_assistant_message_state(
        part_id="msg_1",
        content="partial",
        stream_state="failed_partial",
        error_info={"error_type": "TimeoutError", "error_message": "timed out"},
    )

    updates = mock_db.update_conversation_part.call_args.args[1]
    assert updates["content"] == "partial"
    assert updates["status"] == "failed_partial"
    assert updates["display_metadata"]["display_name"] == "Text output"
    assert updates["error_info"] == {"error_type": "TimeoutError", "error_message": "timed out"}
    assert updates["extra_metadata"]["trace_transcript"] is True
    assert updates["extra_metadata"]["trace_phase_name"] == "text_output"
    assert updates["extra_metadata"]["is_error"] is True
    assert updates["completed_at"] is not None
    assert mock_db.update_conversation_part.call_args.kwargs["bump_structural_version"] is False


# ---------------------------------------------------------------------------
# record_interaction_event
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_record_trace_phase_persists_strict_request_and_response_rows(mock_db):
    async def _echo(part, **_kwargs):
        return part

    mock_db.update_conversation_part.side_effect = [None, None]
    mock_db.create_conversation_part.side_effect = _echo
    started_at = datetime(2026, 4, 26, 12, 0, tzinfo=timezone.utc)
    completed_at = datetime(2026, 4, 26, 12, 0, 1, 250000, tzinfo=timezone.utc)

    result = await ExecutionService.record_trace_phase(
        conversation_id="conv_1",
        call_id="call_1:phase:10:build_prompt",
        parent_call_id="call_1",
        root_call_id="call_1",
        phase_name="build_prompt",
        label="Build prompt",
        seq=10,
        response_seq=11,
        started_at=started_at,
        completed_at=completed_at,
        input_data={"scope": "root"},
        output_data={"message_count": 4},
        display_metadata={
            "icon": "clock",
            "label": "Wrong label",
            "show_in_panel": True,
        },
        extra_metadata={
            "agent_name": "MainAgent",
            "phase_name": "wrong_phase",
            "show_in_timeline": True,
            "trace_phase": False,
        },
    )

    request_part = mock_db.create_conversation_part.await_args_list[0].args[0]
    response_part = mock_db.create_conversation_part.await_args_list[1].args[0]

    assert request_part.seq == 10
    assert request_part.input_data is None
    assert request_part.display_metadata["icon"] == "clock"
    assert request_part.display_metadata["label"] == "Build prompt"
    assert request_part.display_metadata["display_name"] == "Build prompt"
    assert request_part.display_metadata["show_in_panel"] is False
    assert request_part.extra_metadata["trace_phase"] is True
    assert request_part.extra_metadata["phase_name"] == "build_prompt"
    assert request_part.extra_metadata["show_in_timeline"] is False
    assert request_part.extra_metadata["agent_name"] == "MainAgent"
    assert response_part.seq == 11
    assert response_part.output_data is None
    assert response_part.error_info is None
    assert response_part.duration_ms == 1250
    payloads = mock_db.upsert_trace_phase_payloads.await_args.args[0]
    assert len(payloads) == 2
    assert payloads[0].part_id == build_execution_part_id("conv_1", "call_1:phase:10:build_prompt")
    assert payloads[0].payload == {"input_data": {"scope": "root"}}
    # ``agent_lab_trace_phase_payloads.created_at`` is timestamptz — the payload
    # carries an aware UTC instant so asyncpg stores the right moment.
    assert payloads[0].created_at == started_at
    assert payloads[0].created_at.tzinfo is not None
    assert payloads[1].part_id == f"{build_execution_part_id('conv_1', 'call_1:phase:10:build_prompt')}__response"
    assert payloads[1].payload == {"output_data": {"message_count": 4}, "error_info": None}
    assert payloads[1].created_at == completed_at
    assert payloads[1].created_at.tzinfo is not None
    session = mock_db.async_session_factory.session
    assert mock_db.update_conversation_part.await_args_list[0].kwargs["session"] is session
    assert mock_db.update_conversation_part.await_args_list[1].kwargs["session"] is session
    assert mock_db.create_conversation_part.await_args_list[0].kwargs["session"] is session
    assert mock_db.create_conversation_part.await_args_list[1].kwargs["session"] is session
    assert mock_db.upsert_trace_phase_payloads.await_args.kwargs["session"] is session
    assert session.committed is True
    assert session.rolled_back is False
    mock_db.notify_conversation_stream_changed.assert_awaited_once_with("conv_1")
    assert result == response_part


@pytest.mark.asyncio
async def test_record_trace_phase_recovers_seq_collision(mock_db):
    async def _create(part, **_kwargs):
        create_calls.append(part)
        if len(create_calls) == 1:
            raise _seq_collision_error()
        return part

    create_calls: list[ConversationPartData] = []
    mock_db.update_conversation_part.side_effect = [None, None]
    mock_db.create_conversation_part.side_effect = _create
    mock_db.get_conversation_part.return_value = None
    mock_db.reserve_conversation_part_seq_block.return_value = 50
    started_at = datetime(2026, 4, 26, 12, 0, tzinfo=timezone.utc)
    completed_at = datetime(2026, 4, 26, 12, 0, 1, tzinfo=timezone.utc)

    result = await ExecutionService.record_trace_phase(
        conversation_id="conv_1",
        call_id="call_1:phase:10:build_prompt",
        parent_call_id="call_1",
        root_call_id="call_1",
        phase_name="build_prompt",
        label="Build prompt",
        seq=10,
        response_seq=11,
        started_at=started_at,
        completed_at=completed_at,
    )

    assert [part.seq for part in create_calls] == [10, 50, 51]
    assert create_calls[1].part_type == "phase_request"
    assert create_calls[2].part_type == "phase_response"
    assert result == create_calls[2]
    session = mock_db.async_session_factory.session
    mock_db.upsert_trace_phase_payloads.assert_awaited_once()
    assert mock_db.upsert_trace_phase_payloads.await_args.kwargs["session"] is session
    mock_db.repair_conversation_part_seq_counter.assert_awaited_once_with("conv_1", session=session)
    mock_db.reserve_conversation_part_seq_block.assert_awaited_once_with("conv_1", block_size=1, session=session)


@pytest.mark.asyncio
async def test_record_trace_phase_rolls_back_when_sidecar_write_fails(mock_db):
    async def _echo(part, **_kwargs):
        return part

    mock_db.update_conversation_part.side_effect = [None, None]
    mock_db.create_conversation_part.side_effect = _echo
    mock_db.upsert_trace_phase_payloads.side_effect = RuntimeError("sidecar write failed")

    with pytest.raises(RuntimeError, match="sidecar write failed"):
        await ExecutionService.record_trace_phase(
            conversation_id="conv_1",
            call_id="call_1:phase:10:build_prompt",
            parent_call_id="call_1",
            root_call_id="call_1",
            phase_name="build_prompt",
            label="Build prompt",
            seq=10,
            response_seq=11,
            started_at=datetime(2026, 4, 26, 12, 0, tzinfo=timezone.utc),
            completed_at=datetime(2026, 4, 26, 12, 0, 1, tzinfo=timezone.utc),
            input_data={"scope": "root"},
            output_data={"message_count": 4},
        )

    session = mock_db.async_session_factory.session
    assert session.committed is False
    assert session.rolled_back is True
    assert mock_db.create_conversation_part.await_count == 2
    mock_db.notify_conversation_stream_changed.assert_not_awaited()


@pytest.mark.asyncio
async def test_record_trace_phase_rejects_empty_identity_fields(mock_db):
    base_kwargs = {
        "conversation_id": "conv_1",
        "call_id": "call_1:phase:10:build_prompt",
        "parent_call_id": "call_1",
        "root_call_id": "call_1",
        "phase_name": "build_prompt",
        "label": "Build prompt",
        "seq": 10,
        "started_at": datetime(2026, 4, 26, 12, 0, tzinfo=timezone.utc),
        "completed_at": datetime(2026, 4, 26, 12, 0, 1, tzinfo=timezone.utc),
    }

    for field_name in ("conversation_id", "call_id", "phase_name", "label"):
        with pytest.raises(ValueError, match=f"{field_name} must be a non-empty string"):
            await ExecutionService.record_trace_phase(**{**base_kwargs, field_name: ""})

    for field_name in ("parent_call_id", "root_call_id"):
        with pytest.raises(ValueError, match=f"{field_name} must be a non-empty string when provided"):
            await ExecutionService.record_trace_phase(**{**base_kwargs, field_name: ""})

    mock_db.update_conversation_part.assert_not_called()
    mock_db.create_conversation_part.assert_not_called()


@pytest.mark.asyncio
async def test_record_trace_phase_rejects_response_seq_not_after_request_seq(mock_db):
    with pytest.raises(ValueError, match="response_seq must be greater than seq"):
        await ExecutionService.record_trace_phase(
            conversation_id="conv_1",
            call_id="call_1:phase:10:build_prompt",
            parent_call_id="call_1",
            root_call_id="call_1",
            phase_name="build_prompt",
            label="Build prompt",
            seq=10,
            response_seq=10,
            started_at=datetime(2026, 4, 26, 12, 0, tzinfo=timezone.utc),
            completed_at=datetime(2026, 4, 26, 12, 0, 1, tzinfo=timezone.utc),
        )

    mock_db.update_conversation_part.assert_not_called()
    mock_db.create_conversation_part.assert_not_called()


@pytest.mark.asyncio
async def test_record_trace_phase_rejects_bool_seq(mock_db):
    with pytest.raises(ValueError, match="seq must be an int"):
        await ExecutionService.record_trace_phase(
            conversation_id="conv_1",
            call_id="call_1:phase:10:build_prompt",
            parent_call_id="call_1",
            root_call_id="call_1",
            phase_name="build_prompt",
            label="Build prompt",
            seq=True,  # type: ignore[arg-type]
            started_at=datetime(2026, 4, 26, 12, 0, tzinfo=timezone.utc),
            completed_at=datetime(2026, 4, 26, 12, 0, 1, tzinfo=timezone.utc),
        )

    mock_db.update_conversation_part.assert_not_called()
    mock_db.create_conversation_part.assert_not_called()


@pytest.mark.asyncio
async def test_record_trace_phase_rejects_non_object_payloads(mock_db):
    with pytest.raises(ValueError, match="input_data must be a JSON object"):
        await ExecutionService.record_trace_phase(
            conversation_id="conv_1",
            call_id="call_1:phase:10:build_prompt",
            parent_call_id="call_1",
            root_call_id="call_1",
            phase_name="build_prompt",
            label="Build prompt",
            seq=10,
            started_at=datetime(2026, 4, 26, 12, 0, tzinfo=timezone.utc),
            completed_at=datetime(2026, 4, 26, 12, 0, 1, tzinfo=timezone.utc),
            input_data=[],  # type: ignore[arg-type]
        )

    mock_db.update_conversation_part.assert_not_called()
    mock_db.create_conversation_part.assert_not_called()


@pytest.mark.asyncio
async def test_record_trace_phase_rejects_non_object_error_info(mock_db):
    with pytest.raises(ValueError, match="error_info must be a JSON object"):
        await ExecutionService.record_trace_phase(
            conversation_id="conv_1",
            call_id="call_1:phase:10:build_prompt",
            parent_call_id="call_1",
            root_call_id="call_1",
            phase_name="build_prompt",
            label="Build prompt",
            seq=10,
            started_at=datetime(2026, 4, 26, 12, 0, tzinfo=timezone.utc),
            completed_at=datetime(2026, 4, 26, 12, 0, 1, tzinfo=timezone.utc),
            error_info=[],  # type: ignore[arg-type]
        )

    mock_db.update_conversation_part.assert_not_called()
    mock_db.create_conversation_part.assert_not_called()


@pytest.mark.asyncio
async def test_record_trace_phase_rejects_string_started_at(mock_db):
    with pytest.raises(ValueError, match="started_at must be a datetime"):
        await ExecutionService.record_trace_phase(
            conversation_id="conv_1",
            call_id="call_1:phase:10:build_prompt",
            parent_call_id="call_1",
            root_call_id="call_1",
            phase_name="build_prompt",
            label="Build prompt",
            seq=10,
            started_at="2026-04-26T12:00:00",  # type: ignore[arg-type]
            completed_at=datetime(2026, 4, 26, 12, 0, 1, tzinfo=timezone.utc),
        )

    mock_db.update_conversation_part.assert_not_called()
    mock_db.create_conversation_part.assert_not_called()


@pytest.mark.asyncio
async def test_record_interaction_event_persists_timeline_projection(mock_db):
    async def _echo(part):
        return part

    mock_db.create_conversation_part.side_effect = _echo

    result = await ExecutionService.record_interaction_event(
        conversation_id="conv_1",
        call_id="tool_1",
        root_call_id="root_1",
        event_type="approval_required",
        payload={"approval_id": "appr_1"},
        seq=9,
        part_id="interaction_part_1",
    )

    assert result.id == "interaction_part_1"
    assert result.part_type == AGENT_TEXT_PART_TYPE
    assert result.content == ""
    assert result.call_id == "tool_1"
    assert result.parent_call_id == "tool_1"
    assert result.root_call_id == "root_1"
    assert result.seq == 9
    assert result.extra_metadata == {
        "interaction_event_type": "approval_required",
        "interaction_payload": {"approval_id": "appr_1"},
    }


@pytest.mark.asyncio
async def test_record_interaction_event_marks_background_events(mock_db):
    async def _echo(part):
        return part

    mock_db.create_conversation_part.side_effect = _echo

    result = await ExecutionService.record_interaction_event(
        conversation_id="conv_1",
        call_id="tool_1",
        root_call_id="root_1",
        event_type="approval_required",
        payload=None,
        seq=10,
        parent_call_id="parent_override",
        background=True,
        extra_metadata={"source": "test"},
    )

    assert result.id.startswith("interaction_")
    assert result.parent_call_id == "parent_override"
    assert result.extra_metadata == {
        "interaction_event_type": "approval_required",
        "interaction_payload": {},
        "background": True,
        "source": "test",
    }


@pytest.mark.asyncio
async def test_record_interaction_event_rejects_blank_event_type(mock_db):
    with pytest.raises(ValueError, match="event_type is required"):
        await ExecutionService.record_interaction_event(
            conversation_id="conv_1",
            call_id="tool_1",
            root_call_id="root_1",
            event_type="",
            payload={},
            seq=1,
        )
    mock_db.create_conversation_part.assert_not_called()


# ---------------------------------------------------------------------------
# record_delegated_query
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_record_delegated_query_creates_user_part_with_dq_prefix(mock_db):
    async def _echo(part):
        return part

    mock_db.create_conversation_part.side_effect = _echo

    result = await ExecutionService.record_delegated_query(
        conversation_id="conv_1",
        parent_call_id="parent_1",
        root_call_id="root_1",
        content="find my meetings tomorrow",
        seq=42,
        started_at=datetime(2026, 4, 20, 14, 30, 5, tzinfo=timezone.utc),
        user_turn_metadata={
            "archival_recall": {
                "owner_user_id": "auth0|memory-owner",
                "count": 1,
                "memories": [
                    {
                        "id": "memory-1",
                        "content": "The project codename is Indigo Lantern.",
                        "source_conversation_id": "conv-source",
                    }
                ],
            }
        },
    )

    assert result.id.startswith("dq_")
    assert result.part_type == "user"
    assert result.parent_call_id == "parent_1"
    assert result.root_call_id == "root_1"
    assert result.content == "find my meetings tomorrow"
    assert result.seq == 42
    assert result.enrichment_data == {
        "archival_recall": {
            "owner_user_id": "auth0|memory-owner",
            "count": 1,
            "memories": [
                {
                    "id": "memory-1",
                    "content": "The project codename is Indigo Lantern.",
                    "source_conversation_id": "conv-source",
                }
            ],
        }
    }
    # delegated_query is a write from the parent agent's scope — call_id/tool_name
    # on the user-role part are not meaningful, so they must remain None to
    # avoid accidentally linking it to an unrelated tool.
    assert result.call_id is None
    assert result.tool_name is None
