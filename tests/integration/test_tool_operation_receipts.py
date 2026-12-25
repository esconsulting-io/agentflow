"""Once-operation evidence protects the real worker boundary across process loss."""

import asyncio
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
from uuid import uuid4

from aiohttp import web
import pytest
import sqlalchemy as sa

from agentflow_core import conversation_part_store
from agentflow_core.batch import async_job_recovery, job_store
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.database.connection import get_async_session
from agentflow_core.execution.recording import ExecutionService
from agentflow_core.execution.root_turn import hold_root_turn
from agentflow_core.execution.root_turn_authority import bind_root_turn
from agentflow_core.job_admission import JobMetadata
from agentflow_core.tools.operation_receipts import operation_key
from agentflow_core.tools.runtime_context import build_tool_runtime_context
from tests.fixtures.fast_child import create_fast_child
from tests.integration import test_root_turn_ownership as ownership

conversation = ownership.conversation
pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.prepared_catalog("OPENAI_API_KEY")]


@pytest.mark.parametrize(
    ("captured_policy", "first_policy", "replay_policy", "failure_text"),
    [
        pytest.param("once", "once", "once", "earlier attempt", id="same-once-policy"),
        pytest.param("once", "once", "none", "replay policy changed", id="policy-weakened"),
        pytest.param(None, "unclassified", "none", "earlier attempt", id="historical-unclassified"),
    ],
)
async def test_crashed_once_worker_is_not_reexecuted_after_stale_recovery(
    conversation, processing_tenant, captured_policy, first_policy, replay_policy, failure_text
):
    effects = []

    async def apply(request):
        effects.append(await request.json())
        return web.json_response({"accepted": True})

    app = web.Application()
    app.router.add_post("/effect", apply)
    server = web.AppRunner(app)
    await server.setup()
    site = web.TCPSite(server, "127.0.0.1", 0)
    await site.start()
    port = server.addresses[0][1]
    call_id, job_id = f"effect-{uuid4()}", f"effect-job-{uuid4()}"
    parent = await ConversationService.create_run(
        conversation_id=conversation.id,
        root_call_id="restart-parent",
        user_id=ownership.OWNER,
    )
    async with hold_root_turn(tenant_id=processing_tenant, conversation_id=conversation.id, run_id=parent.id) as lease:
        with bind_root_turn(lease):
            seq = await conversation_part_store.reserve_conversation_part_seq_block(conversation.id, block_size=1)
            await ExecutionService.start_execution_part(
                call_id=call_id,
                conversation_id=conversation.id,
                tool_name="restart_once_effect",
                part_type="tool_request",
                input_data={},
                parent_call_id="restart-parent",
                root_call_id="restart-parent",
                status="queued",
                seq=seq,
            )
    await job_store.create_job(
        job_id,
        ownership.OWNER,
        [{}],
        JobMetadata(
            operation="tool_async",
            config={
                "conversation_id": conversation.id,
                "tool_call_id": call_id,
                **({"tool_replay_policy": captured_policy} if captured_policy is not None else {}),
                "parent_call_id": "restart-parent",
                "root_call_id": "restart-parent",
                "tool_name": "restart_once_effect",
            },
        ),
    )

    async def worker(mode, policy):
        process = await create_fast_child(
            "-m",
            "tests.fixtures.tool_operation_worker",
            processing_tenant,
            conversation.id,
            conversation.agent_id,
            ownership.OWNER,
            job_id,
            call_id,
            f"http://127.0.0.1:{port}/effect",
            mode,
            policy,
            warm=True,
            reports_ready=True,
            cold=mode == "crash" and first_policy == replay_policy,
            cwd=Path(__file__).parents[2],
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            env=dict(os.environ),
        )
        try:
            output, _ = await asyncio.wait_for(process.communicate(), timeout=25)
        finally:
            if process.returncode is None:
                process.kill()
                await process.wait()
        return process.returncode, output.decode()

    try:
        code, output = await worker("crash", first_policy)
        assert code == 74, output
        assert len(effects) == 1
        async with get_async_session() as session, session.begin():
            await session.execute(
                sa.text("UPDATE batch_jobs SET lease_expires_at=:expired,heartbeat_at=:expired WHERE id=:id"),
                {"id": job_id, "expired": datetime.now(timezone.utc) - timedelta(minutes=10)},
            )
        recovered = await async_job_recovery.recover_stale_async_jobs()
        assert recovered == 1
        assert (await job_store.get_status(job_id))["status"] == "queued"
        code, output = await worker("replay", replay_policy)
        assert code == 0, output
        assert len(effects) == 1
        status = await job_store.get_status(job_id)
        assert status["status"] == "failed"
        assert failure_text in status["error"].lower()
        runtime = build_tool_runtime_context(
            call_id=call_id, tenant_id=processing_tenant, conversation_id=conversation.id
        )
        assert effects == [{"idempotency_key": operation_key(runtime)}]
        async with get_async_session() as session:
            receipts = (await session.execute(sa.text("SELECT * FROM tool_operation_receipts"))).mappings().all()
        if captured_policy is None:
            assert receipts == []
            return
        [receipt] = receipts
        assert receipt["status"] == "started" and receipt["finished_at"] is None
        assert set(receipt) == {"idempotency_key", "intent_digest", "attempt_id", "status", "created_at", "finished_at"}
    finally:
        await server.cleanup()


async def test_once_receipt_covers_generator_effects_and_retains_only_evidence(processing_tenant):
    from sqlalchemy.engine import Engine

    from agentflow_core.models.executable import EventType
    from agentflow_core.tools.progress import ToolProgress
    from agentflow_core.tools.runtime_context import ToolRuntimeContext
    from agentflow_core.tools.tool import Tool

    started, release = asyncio.Event(), asyncio.Event()
    mutations, statements = [], []

    def observe(_connection, _cursor, statement, _parameters, _context, _many):
        if "tool_operation_receipts" in statement and "SELECT status" not in statement:
            statements.append(statement.split()[0])

    async def mutate(*, runtime: ToolRuntimeContext):
        started.set()
        yield ToolProgress(phase="working", status="Waiting before mutation")
        await release.wait()
        mutations.append(runtime.execution.idempotency_key)
        yield {"authorized_secret_result": "result-owned-by-transcript-not-journal"}

    call_id = str(uuid4())
    runtime = build_tool_runtime_context(call_id=call_id, tenant_id=processing_tenant)
    instance = Tool(name="generator_once", description="Mutate through a generator", func=mutate, side_effects="once")

    async def consume():
        return [event async for event in instance.run("{}", runtime=runtime, verbose=False)]

    sa.event.listen(Engine, "before_cursor_execute", observe)
    task = asyncio.create_task(consume())
    try:
        await asyncio.wait_for(started.wait(), timeout=3)
        async with get_async_session() as session:
            status = await session.scalar(
                sa.text("SELECT status FROM tool_operation_receipts WHERE idempotency_key=:key"),
                {"key": operation_key(runtime)},
            )
        assert status == "started" and mutations == []
        release.set()
        events = await asyncio.wait_for(task, timeout=5)
        [end] = [event for event in events if event.type == EventType.END]
        assert end.content["result"] == {"authorized_secret_result": "result-owned-by-transcript-not-journal"}
        assert statements == ["INSERT", "UPDATE"]
        statements.clear()
        replay = await consume()
        [error] = [event for event in replay if event.type == EventType.ERROR]
        assert error.content["error_type"] == "TOOL_OPERATION_ALREADY_COMPLETED"
        assert not [event for event in replay if event.type == EventType.END]
        assert mutations == [operation_key(runtime)] and statements == ["INSERT", "SELECT"]
        # Provider call IDs are scoped, not guaranteed unique across unrelated roots.
        independent = build_tool_runtime_context(
            call_id=call_id,
            root_call_id="independent-root",
            tenant_id=processing_tenant,
        )
        independent_events = [event async for event in instance.run("{}", runtime=independent, verbose=False)]
        assert [event.content["result"] for event in independent_events if event.type == EventType.END] == [
            {"authorized_secret_result": "result-owned-by-transcript-not-journal"}
        ]
        assert mutations == [operation_key(runtime), operation_key(independent)]
    finally:
        release.set()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        sa.event.remove(Engine, "before_cursor_execute", observe)


async def test_failed_once_generator_retains_unknown_outcome_and_refuses_reentry(processing_tenant):
    from agentflow_core.models.executable import EventType
    from agentflow_core.tools.progress import ToolProgress
    from agentflow_core.tools.tool import Tool

    effects = []

    async def apply_then_fail():
        yield ToolProgress(phase="working", status="Applying one action")
        effects.append("applied")
        raise RuntimeError("Connection ended after the action")

    runtime = build_tool_runtime_context(call_id=str(uuid4()), tenant_id=processing_tenant)
    tool = Tool(name="ambiguous_generator", description="Apply then fail", func=apply_then_fail, side_effects="once")
    first = [event async for event in tool.run("{}", runtime=runtime, verbose=False)]
    assert [event.content["error_type"] for event in first if event.type == EventType.ERROR] == ["RuntimeError"]
    assert not [event for event in first if event.type == EventType.END]
    async with get_async_session() as session:
        receipt = (
            (
                await session.execute(
                    sa.text("SELECT status,finished_at FROM tool_operation_receipts WHERE idempotency_key=:key"),
                    {"key": operation_key(runtime)},
                )
            )
            .mappings()
            .one()
        )
    assert receipt["status"] == "unknown" and receipt["finished_at"] is not None
    replay = [event async for event in tool.run("{}", runtime=runtime, verbose=False)]
    assert [event.content["error_type"] for event in replay if event.type == EventType.ERROR] == [
        "TOOL_OPERATION_OUTCOME_UNKNOWN"
    ]
    assert not [event for event in replay if event.type == EventType.END]
    assert effects == ["applied"]
