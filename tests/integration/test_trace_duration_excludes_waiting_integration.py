"""``duration_ms`` must measure the work, not the wait bolted onto either end.

A ``conversation_parts`` row's ``duration_ms`` is derived by
``complete_execution_part_atomic`` from ``completed_at - started_at``. Both ends
are only trustworthy when they are captured when the work happened rather than
by whoever got round to writing the row. Two producers got that wrong:

* **An approval-gated executable** writes its execution request row at dispatch
  and only then asks a human. The gate is a strict prefix of the work —
  ``Tool._do`` runs it before it touches the wrapped function — so the
  approver's think-time sat inside the tool's ``duration_ms``. A 200ms tool
  read as however long someone took to click.
* **Stale-job recovery** settles a crashed worker's execution row with the
  instant the sweep ran rather than the instant the work stopped. The true
  instant was already recorded on ``batch_job_items.processed_at`` by the
  worker itself; the recovery query simply did not select it.

Both are driven through their real producer against a migrated PostgreSQL
database. The arithmetic under test lives in the database layer, so a stubbed
session would only test a reimplementation of it. Each headline test states the
defect directly: **hold the work fixed, grow the wait, assert ``duration_ms``
does not move.**
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
import json
from typing import Any
import uuid

from asyncpg.exceptions import InvalidCatalogNameError
import pytest
import sqlalchemy as sa

from agentflow_core.agents.response_write_fences import bind_response_root, standalone_conversation_writer
from agentflow_core.approval_config import ApprovalConfig
from agentflow_core.batch.async_job_recovery import recover_stale_async_jobs
from agentflow_core.batch.job_store import create_job, mark_processing, save_results
from agentflow_core.chat_runs.agent_chat_runtime import settle_conversation_run
from agentflow_core.context.tool_context import clear_context
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.database.connection import get_current_tenant, get_database, set_current_tenant
from agentflow_core.database.conversation_part_read_store import ConversationPartReadStore
from agentflow_core.database.job_control.job_identity import TOOL_ASYNC_JOB_ID_PREFIX, async_job_id
from agentflow_core.execution.recording import ExecutionService
from agentflow_core.execution_contract import (
    RootTurnAuthorityLost,
    build_execution_part_id,
    build_execution_response_part_id,
)
from agentflow_core.job_admission import JobMetadata
from agentflow_core.models.approval_models import ApprovalStatus
from agentflow_core.models.executable import EventType
from agentflow_core.tools import executable_approval
from agentflow_core.tools.approval_manager import get_approval_manager
from agentflow_core.tools.runtime_context import build_tool_runtime_context
from agentflow_core.tools.tool import Tool
from tests.fixtures.principals import canonical_test_user_id, set_full_context_fixture

pytestmark = [
    pytest.mark.integration,
    pytest.mark.database,
    pytest.mark.usefixtures("processing_tenant"),
]

_TEST_USER_ID = canonical_test_user_id("duration-tester")

# One tool that takes WORK_MS to run, dispatched at DISPATCHED_AT. Everything
# between dispatch and RESOLVED_AT is somebody else's wait.
DISPATCHED_AT = datetime(2026, 8, 8, 12, 0, 0, tzinfo=timezone.utc)
REQUESTED_AT = datetime(2026, 8, 8, 12, 0, 0, 100_000, tzinfo=timezone.utc)
WORK_MS = 250


@pytest.fixture(autouse=True)
async def _bind_duration_tester(processing_tenant: str):
    """Bind the principal after the disposable tenant database is live."""
    clear_context()
    set_full_context_fixture(bearer_token=None, tenant_id=processing_tenant, user_id=_TEST_USER_ID)
    set_current_tenant(processing_tenant)
    try:
        yield
    finally:
        clear_context()


async def _new_conversation() -> str:
    conversation = await ConversationService.create_conversation(
        owner_user_id=_TEST_USER_ID,
        title="trace duration",
    )
    return conversation.id


@asynccontextmanager
async def _live_writer(conversation_id: str, call_id: str) -> AsyncIterator[None]:
    async with standalone_conversation_writer(
        conversation_id=conversation_id,
        call_id=call_id,
        parent_call_id=None,
        user_id=_TEST_USER_ID,
        message_id=None,
        agent_id=None,
    ) as run:
        assert run is not None
        with bind_response_root(call_id):
            yield
            assert await settle_conversation_run(run_id=run.id, status="completed") is None


async def _part(conversation_id: str, call_id: str) -> Any:
    db = await get_database()
    return await ConversationPartReadStore(db).get_conversation_part(build_execution_part_id(conversation_id, call_id))


# ── approval gates: the approver's think-time is not the tool's runtime ──


def _approval_calc_tool() -> Tool:
    """A real tool with a real body, so an executed run is observable in its result."""

    async def approval_calc(a: int, b: int) -> int:
        return a + b

    return Tool(
        name="approval_calc",
        description="Adds two numbers.",
        func=approval_calc,
        approval_config=ApprovalConfig(enabled=True, timeout_seconds=None),
    )


async def _run_approved_tool(
    monkeypatch: pytest.MonkeyPatch,
    *,
    conversation_id: str,
    call_id: str,
    approval_wait: timedelta,
    decision: ApprovalStatus = ApprovalStatus.APPROVED,
) -> list[Any]:
    """Drive one approval-gated tool through ``Tool.run`` and answer its gate.

    The approval helper reads its clock exactly twice — once when the gate opens
    and once when it resolves — so scripting those two readings grows the wait
    without any real waiting.
    """
    readings = iter([REQUESTED_AT, REQUESTED_AT + approval_wait])

    def _scripted_now() -> datetime:
        return next(readings)

    monkeypatch.setattr(executable_approval, "utc_now_aware", _scripted_now)

    tool = _approval_calc_tool()
    events: list[Any] = []
    async for event in tool.run(
        runtime=build_tool_runtime_context(
            call_id=call_id, root_call_id=call_id, conversation_id=conversation_id, user_id=_TEST_USER_ID
        ),
        input=json.dumps({"a": 2, "b": 3}),
        call_id=call_id,
        conversation_id=conversation_id,
        stream=True,
        verbose=False,
    ):
        events.append(event)
        if event.type == EventType.APPROVAL_REQUIRED:
            await get_approval_manager().respond_to_approval(
                event.content["id"],
                status=decision,
                approver_id=_TEST_USER_ID,
                reason="duration regression test",
            )
    return events


async def _start_gated_tool_row(monkeypatch: pytest.MonkeyPatch, conversation_id: str, call_id: str) -> None:
    """Write the request row the way the tool executor does: at dispatch."""
    monkeypatch.setattr("agentflow_core.execution.recording.utc_now_aware", lambda: DISPATCHED_AT)
    await ExecutionService.start_execution_part(
        call_id=call_id,
        conversation_id=conversation_id,
        root_call_id=call_id,
        tool_name="approval_calc",
        part_type="tool_request",
        input_data={"a": 2, "b": 3},
        seq=1,
        status="running",
    )
    monkeypatch.undo()


@pytest.mark.asyncio
async def test_approved_tool_duration_ignores_however_long_the_approver_took(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Hold the work fixed, grow the approval wait: the recorded duration must not move.

    A human gate has no upper bound at all, so this is the whole defect in one
    assertion. Only ``approval_wait_ms`` may grow with the wait.
    """
    durations: list[int | None] = []
    approval_waits: list[int] = []

    for approval_wait in (timedelta(milliseconds=400), timedelta(hours=2)):
        conversation_id = await _new_conversation()
        call_id = f"call_{uuid.uuid4().hex[:12]}"
        async with _live_writer(conversation_id, call_id):
            with monkeypatch.context() as patch:
                await _start_gated_tool_row(patch, conversation_id, call_id)
                events = await _run_approved_tool(
                    patch,
                    conversation_id=conversation_id,
                    call_id=call_id,
                    approval_wait=approval_wait,
                )

            # Faithfulness guard: the gate must have been answered AND the wrapped
            # function must have actually run. A tool that raised before its body —
            # the classic too-thin fixture — would leave every assertion below
            # measuring a failure path while the test still passed.
            event_types = [event.type for event in events]
            assert EventType.APPROVAL_REQUIRED in event_types, event_types
            assert EventType.APPROVAL_APPROVED in event_types, event_types
            terminal_results = [
                event.content.get("result")
                for event in events
                if event.type == EventType.END and isinstance(event.content, dict)
            ]
            assert 5 in terminal_results, f"the approved tool never ran its body: {terminal_results}"

            # The completion instant is the caller's; holding it a fixed WORK_MS
            # after the gate resolved is what pins "the work" across both runs.
            finished_at = REQUESTED_AT + approval_wait + timedelta(milliseconds=WORK_MS)
            await ExecutionService.complete_execution_part(
                part_id=build_execution_part_id(conversation_id, call_id),
                output_data={"result": 5},
                status="completed",
                completed_at=finished_at,
            )
            row = await _part(conversation_id, call_id)
            durations.append(row.duration_ms)
            approval_waits.append(row.extra_metadata["approval_wait_ms"])

    assert durations == [WORK_MS, WORK_MS], f"approval wait leaked into the tool's duration: {durations}"
    assert approval_waits == [400, 7_200_000], f"the wait was discarded rather than named: {approval_waits}"


@pytest.mark.asyncio
async def test_approved_tool_records_when_its_approval_was_requested(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The row keeps the dispatch-to-approval story, not just a shorter duration."""
    conversation_id = await _new_conversation()
    call_id = f"call_{uuid.uuid4().hex[:12]}"
    async with _live_writer(conversation_id, call_id):
        with monkeypatch.context() as patch:
            await _start_gated_tool_row(patch, conversation_id, call_id)
            await _run_approved_tool(
                patch,
                conversation_id=conversation_id,
                call_id=call_id,
                approval_wait=timedelta(seconds=90),
            )

    row = await _part(conversation_id, call_id)
    assert row.started_at == REQUESTED_AT + timedelta(seconds=90), (
        "the row still starts at dispatch, so the approval wait is inside its duration"
    )
    assert row.extra_metadata["approval_requested_at"] == REQUESTED_AT.isoformat()
    assert row.extra_metadata["approval_wait_ms"] == 90_000


@pytest.mark.asyncio
async def test_denied_tool_reports_the_wait_it_had_rather_than_work_it_never_did(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A refused gate ran no work at all, and the row must not claim otherwise."""
    conversation_id = await _new_conversation()
    call_id = f"call_{uuid.uuid4().hex[:12]}"
    async with _live_writer(conversation_id, call_id):
        with monkeypatch.context() as patch:
            await _start_gated_tool_row(patch, conversation_id, call_id)
            events = await _run_approved_tool(
                patch,
                conversation_id=conversation_id,
                call_id=call_id,
                approval_wait=timedelta(minutes=5),
                decision=ApprovalStatus.DENIED,
            )

    assert EventType.APPROVAL_DENIED in [event.type for event in events]
    row = await _part(conversation_id, call_id)
    assert row.extra_metadata["approval_wait_ms"] == 300_000
    assert row.started_at == REQUESTED_AT + timedelta(minutes=5), (
        "a denied tool still reads as having run for the length of the approval wait"
    )


@pytest.mark.asyncio
async def test_approval_restamp_preserves_the_rows_dispatch_metadata(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The turn's reasoning payload rides on this row; the restamp must not drop it."""
    conversation_id = await _new_conversation()
    call_id = f"call_{uuid.uuid4().hex[:12]}"
    async with _live_writer(conversation_id, call_id):
        with monkeypatch.context() as patch:
            patch.setattr("agentflow_core.execution.recording.utc_now_aware", lambda: DISPATCHED_AT)
            await ExecutionService.start_execution_part(
                call_id=call_id,
                conversation_id=conversation_id,
                root_call_id=call_id,
                tool_name="approval_calc",
                part_type="tool_request",
                input_data={"a": 2, "b": 3},
                seq=1,
                status="running",
                extra_metadata={"thought_signature": "sig_abc"},
            )
            patch.undo()
            await _run_approved_tool(
                patch,
                conversation_id=conversation_id,
                call_id=call_id,
                approval_wait=timedelta(seconds=5),
            )

    row = await _part(conversation_id, call_id)
    assert row.extra_metadata["thought_signature"] == "sig_abc"
    assert row.extra_metadata["approval_wait_ms"] == 5_000


@pytest.mark.asyncio
async def test_approval_leaves_a_settled_row_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    """A row cancelled while its approval was outstanding keeps its finished duration.

    Cancellation writes a terminal status straight onto the request row.
    Restamping ``started_at`` afterwards would rewrite the duration of an
    execution that is already over.
    """
    conversation_id = await _new_conversation()
    call_id = f"call_{uuid.uuid4().hex[:12]}"
    async with _live_writer(conversation_id, call_id):
        with monkeypatch.context() as patch:
            await _start_gated_tool_row(patch, conversation_id, call_id)
            await ExecutionService.complete_execution_part(
                part_id=build_execution_part_id(conversation_id, call_id),
                output_data={"cancelled": True},
                status="cancelled",
                completed_at=DISPATCHED_AT + timedelta(milliseconds=WORK_MS),
            )
            await _run_approved_tool(
                patch,
                conversation_id=conversation_id,
                call_id=call_id,
                approval_wait=timedelta(hours=1),
            )

    row = await _part(conversation_id, call_id)
    assert row.status == "cancelled"
    assert row.started_at == DISPATCHED_AT
    assert row.duration_ms == WORK_MS
    assert "approval_wait_ms" not in row.extra_metadata


@pytest.mark.asyncio
async def test_a_failing_restamp_never_costs_the_approval_decision(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The gate must survive a broken trace write, decision intact.

    The restamp sits between the approver's answer and the terminal approval
    event, so an exception escaping it abandons the generator and drops the
    decision the caller is waiting on — trading a real approval outcome for a
    timestamp. The database layer raises outside SQLAlchemy's wrapping too: a
    bad tenant surfaces a raw ``asyncpg.InvalidCatalogNameError``.
    """
    conversation_id = await _new_conversation()
    call_id = f"call_{uuid.uuid4().hex[:12]}"

    async def _explode(*_args: Any, **_kwargs: Any) -> None:
        raise InvalidCatalogNameError("database does not exist")

    async with _live_writer(conversation_id, call_id):
        with monkeypatch.context() as patch:
            await _start_gated_tool_row(patch, conversation_id, call_id)
            patch.setattr(ExecutionService, "begin_approved_execution_part", _explode)
            events = await _run_approved_tool(
                patch,
                conversation_id=conversation_id,
                call_id=call_id,
                approval_wait=timedelta(seconds=30),
                decision=ApprovalStatus.DENIED,
            )

    assert EventType.APPROVAL_DENIED in [event.type for event in events], (
        "a failed trace-row correction swallowed the approval decision"
    )
    row = await _part(conversation_id, call_id)
    assert row.started_at == DISPATCHED_AT, "the failed restamp must leave the row exactly as it was"


# ── stale-job recovery: the sweep did not do the work, so it may not date it ──


async def _crashed_async_job(
    *,
    conversation_id: str,
    call_id: str,
    part_started_at: datetime,
    item_processed_at: datetime | None,
    item_status: str = "completed",
) -> str:
    """Leave one claimed async job exactly as a killed worker would leave it.

    The worker saved its item result and died before marking the job terminal,
    which is the only window in which recovery reaches a terminal classification
    at all.
    """
    job_id = async_job_id(TOOL_ASYNC_JOB_ID_PREFIX, conversation_id, call_id)
    db = await get_database()

    async with db.async_session_factory() as session:
        await session.execute(
            sa.text("UPDATE conversation_parts SET started_at = :started_at WHERE id = :part_id"),
            {"started_at": part_started_at, "part_id": build_execution_part_id(conversation_id, call_id)},
        )
        await session.commit()

    await create_job(
        job_id,
        _TEST_USER_ID,
        [{"tool_call_id": call_id, "tool_name": "background_tool", "input": {}}],
        JobMetadata(
            operation="tool_async",
            config={
                "tool_call_id": call_id,
                "tool_name": "background_tool",
                "conversation_id": conversation_id,
                "root_call_id": call_id,
                "parent_call_id": None,
            },
        ),
    )
    ownership = await mark_processing(job_id)
    assert ownership is not None, "the job was not claimable, so nothing below exercises recovery"
    if item_status == "completed":
        await save_results(ownership, [{"index": 0, "success": True, "result": {"ok": True}, "error": None}])
    else:
        await save_results(ownership, [{"index": 0, "success": False, "result": None, "error": "worker died"}])

    async with db.async_session_factory() as session:
        # The worker's own clock, then the expired lease that makes the job
        # visible to the sweep.
        await session.execute(
            sa.text("UPDATE batch_job_items SET processed_at = :processed_at WHERE job_id = :job_id"),
            {"processed_at": item_processed_at, "job_id": job_id},
        )
        await session.execute(
            sa.text("UPDATE batch_jobs SET lease_expires_at = :expired WHERE id = :job_id"),
            {"expired": datetime.now(timezone.utc) - timedelta(seconds=1), "job_id": job_id},
        )
        await session.commit()
    return job_id


async def _queued_background_row(conversation_id: str, call_id: str) -> None:
    async with _live_writer(conversation_id, call_id):
        await ExecutionService.start_execution_part(
            call_id=call_id,
            conversation_id=conversation_id,
            root_call_id=call_id,
            tool_name="background_tool",
            part_type="tool_request",
            input_data={},
            seq=1,
            status="running",
        )


@pytest.mark.asyncio
async def test_recovered_duration_ignores_however_late_the_sweep_ran() -> None:
    """Hold the work fixed, delay the sweep: the recovered duration must not move.

    The sweep fires whenever the processing lease happens to expire — up to the
    full 900s async lease after the work stopped — so dating the row with sweep
    time inflates every crashed execution's duration by an arbitrary slice of
    that lease.
    """
    durations: list[int | None] = []

    for sweep_delay in (timedelta(seconds=3), timedelta(seconds=880)):
        conversation_id = await _new_conversation()
        call_id = f"call_{uuid.uuid4().hex[:12]}"
        await _queued_background_row(conversation_id, call_id)

        stopped_at = datetime.now(timezone.utc) - sweep_delay
        await _crashed_async_job(
            conversation_id=conversation_id,
            call_id=call_id,
            part_started_at=(stopped_at - timedelta(milliseconds=WORK_MS)),
            item_processed_at=stopped_at,
        )

        assert await recover_stale_async_jobs(tenant_id=get_current_tenant()) == 1, (
            "the sweep recovered nothing, so the assertions below cover nothing"
        )
        row = await _part(conversation_id, call_id)
        assert row.status == "completed", row.status
        durations.append(row.duration_ms)

    assert durations == [WORK_MS, WORK_MS], f"sweep lag leaked into the recovered duration: {durations}"


@pytest.mark.asyncio
async def test_recovered_failure_is_dated_by_the_worker_not_the_sweep(monkeypatch: pytest.MonkeyPatch) -> None:
    """The failed classification has the same honest source as the completed one.

    An async job carries exactly one item, so a ``failed`` classification means
    that item was written — with its ``processed_at`` — by the worker before it
    died.
    """
    conversation_id = await _new_conversation()
    call_id = f"call_{uuid.uuid4().hex[:12]}"
    await _queued_background_row(conversation_id, call_id)

    stopped_at = datetime.now(timezone.utc) - timedelta(seconds=500)
    await _crashed_async_job(
        conversation_id=conversation_id,
        call_id=call_id,
        part_started_at=(stopped_at - timedelta(milliseconds=WORK_MS)),
        item_processed_at=stopped_at,
        item_status="failed",
    )

    complete = ExecutionService.complete_execution_part
    rejected_unrecorded_payload = False

    async def settle_recorded_result(**kwargs: Any):
        nonlocal rejected_unrecorded_payload
        # Enter only through the real unbound sweep and its DB-derived cleanup
        # frame. Matching status/clock must not permit an unrecorded result.
        forged = {"error_message": "unrecorded result", "error_type": "ForgedRecovery"}
        with pytest.raises(RootTurnAuthorityLost):
            await complete(**{**kwargs, "output_data": forged, "error_info": forged})
        rejected_unrecorded_payload = True
        return await complete(**kwargs)

    monkeypatch.setattr(ExecutionService, "complete_execution_part", staticmethod(settle_recorded_result))
    assert await recover_stale_async_jobs(tenant_id=get_current_tenant()) == 1
    assert rejected_unrecorded_payload
    row = await _part(conversation_id, call_id)
    assert row.status == "failed"
    assert row.duration_ms == WORK_MS, f"a failed recovery is still dated by the sweep: {row.duration_ms}"


@pytest.mark.asyncio
async def test_recovery_marks_a_row_it_cannot_date_instead_of_inventing_one() -> None:
    """With no recorded instant the duration is unknown, and the row says so.

    Every current writer stamps ``processed_at`` in the same UPDATE that moves
    an item to a terminal status, so this is the guard against a row that
    somehow lacks it: the sweep time is used because a terminal row must carry
    some ``completed_at``, and the marker tells a reader the resulting
    ``duration_ms`` is a recovery artifact rather than a measurement.
    """
    conversation_id = await _new_conversation()
    call_id = f"call_{uuid.uuid4().hex[:12]}"
    await _queued_background_row(conversation_id, call_id)

    await _crashed_async_job(
        conversation_id=conversation_id,
        call_id=call_id,
        part_started_at=(datetime.now(timezone.utc) - timedelta(seconds=600)),
        item_processed_at=None,
    )

    assert await recover_stale_async_jobs(tenant_id=get_current_tenant()) == 1
    db = await get_database()
    response_row = await ConversationPartReadStore(db).get_conversation_part(
        build_execution_response_part_id(build_execution_part_id(conversation_id, call_id))
    )
    assert response_row.extra_metadata["completed_at_source"] == "stale_recovery_sweep", (
        "an undatable recovery reports a confident duration with nothing marking it as a guess"
    )
