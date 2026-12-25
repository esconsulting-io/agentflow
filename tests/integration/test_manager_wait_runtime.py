"""A background manager receives child notices as ordinary turns, through Stop and claim recovery.

Real PostgreSQL, Redis, batch worker, outbox, wake jobs, capacity and cancellation registry; only the provider SDK
is substituted. The worker has one capacity slot, so the leaves can only run while their idle manager has released it.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
from types import SimpleNamespace
import uuid

import pytest
import pytest_asyncio
import sqlalchemy as sa

from agentflow_core import conversation_part_store
from agentflow_core.agents.tool_runners import _background_child_context
from agentflow_core.batch import async_job_recovery, internal_wake_jobs, job_store, subtree_cancellation
from agentflow_core.budget.providers import tenant_budget_context
from agentflow_core.bundled.tools.internal.background_sub_agents import get_agent_progress
from agentflow_core.cancellation import is_call_active
from agentflow_core.catalog.agent_definition_store import AgentDefinitionStore
from agentflow_core.catalog_authoring.agent_catalog_store import AgentCatalogStore
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.database.connection import get_async_session, get_database, set_current_tenant
from agentflow_core.database.job_control import job_identity
from agentflow_core.execution.recording import ExecutionService
from agentflow_core.execution.root_turn import hold_root_turn
from agentflow_core.execution.root_turn_authority import bind_root_turn
from agentflow_core.execution.runtime_context import AgentInvocationMode, RuntimeContext
from agentflow_core.execution.runtime_partition import bound_scope_partition
from agentflow_core.job_admission import JobMetadata
from agentflow_core.models.agent_models import AgentConfig
from agentflow_core.utils.async_tasks import drain_background_tasks
from agentflow_core.workers.batch_capacity import BatchJobBackgroundCapacity
from agentflow_core.workers.batch_worker import BatchJobWorker
from tests.fixtures.internal_proxy import configure_test_internal_proxy
from tests.fixtures.tenant_model_policy import (
    platform_model_policy,
    use_platform_provider_keys,
    use_tenant_model_policy,
)
from tests.integration.conftest import CompletionIntent, provider_user_text
from tests.integration.test_parent_sub_agent_stop import parent_control_runtime, stop, subtree_jobs
from tests.integration.test_root_background_cancellation import ROOT, statuses

pytestmark = [pytest.mark.integration, pytest.mark.database]

FINDINGS = {"LEAF_TASK_A": "finding A=11", "LEAF_TASK_B": "finding B=22"}


@dataclass
class ManagerTree:
    state: CompletionIntent
    leaf_name: str
    manager_call: str
    manager_job: str
    capacity: BatchJobBackgroundCapacity
    manager_inputs: list[dict] = field(default_factory=list)
    leaf_tasks: list[str] = field(default_factory=list)
    leaf_started: asyncio.Event = field(default_factory=asyncio.Event)
    # One gate per leaf task; a leaf answers only once its gate opens.
    leaf_gates: dict[str, asyncio.Event] = field(default_factory=lambda: {task: asyncio.Event() for task in FINDINGS})

    def open_gates(self, *tasks: str) -> None:
        for task in tasks or tuple(self.leaf_gates):
            self.leaf_gates[task].set()


def _function_call(index: int, name: str, arguments: dict) -> list[SimpleNamespace]:
    item_id, call_id = f"fc_{uuid.uuid4().hex}", f"call_{uuid.uuid4().hex}"
    item = {"type": "function_call", "call_id": call_id, "id": item_id, "name": name}
    return [
        SimpleNamespace(
            type="response.output_item.added",
            output_index=index,
            item=SimpleNamespace(**item, arguments="", model_dump=lambda: {**item, "arguments": ""}),
        ),
        SimpleNamespace(
            type="response.function_call_arguments.done",
            output_index=index,
            item_id=item_id,
            arguments=json.dumps(arguments),
        ),
    ]


def _tool_names(call: dict) -> set[str]:
    return {tool.get("name") or tool.get("function", {}).get("name") for tool in call.get("tools") or []}


async def _create_manager_job(state: CompletionIntent) -> tuple[str, str]:
    """Admit a real root and persist its dispatch before the real child worker claims it."""
    call_id = f"manager_{uuid.uuid4().hex}"
    job_id = job_identity.sub_agent_async_job_id(state.cid, call_id)
    query = "MANAGE_TASK: collect both leaf findings and report their total."
    started_at = datetime.now(timezone.utc)
    with bound_scope_partition(state.partition):
        run = await ConversationService.create_run(
            conversation_id=state.cid, root_call_id=ROOT, user_id=state.owner, message_id=None
        )
        async with hold_root_turn(tenant_id=state.tenant, conversation_id=state.cid, run_id=run.id) as lease:
            with bind_root_turn(lease):
                request_seq = await conversation_part_store.reserve_conversation_part_seq_block(state.cid, block_size=1)
                await ExecutionService.start_execution_part(
                    call_id,
                    state.cid,
                    state.child_name,
                    "sub_agent_request",
                    {"message": query, "blocking": False},
                    parent_call_id=ROOT,
                    root_call_id=ROOT,
                    seq=request_seq,
                    status="queued",
                )
                block = await conversation_part_store.reserve_conversation_part_seq_block(state.cid)
                await ExecutionService.record_delegated_query(
                    conversation_id=state.cid,
                    parent_call_id=call_id,
                    root_call_id=ROOT,
                    content=query,
                    seq=block,
                    started_at=started_at,
                )
                await job_store.create_job(
                    job_id,
                    state.owner,
                    [
                        {
                            "tool_call_id": call_id,
                            "tool_name": state.child_name,
                            "input": {"message": query, "blocking": False},
                        }
                    ],
                    JobMetadata(
                        operation="sub_agent_async",
                        budget_context=tenant_budget_context(state.tenant).model_dump(mode="json", by_alias=True),
                        model_policy_overlay=None,
                        runtime_scope_snapshot=None,
                        config={
                            "operation": "sub_agent_async",
                            "mode": "non_blocking",
                            "agent_id": state.agent_id,
                            "conversation_id": state.cid,
                            "message_id": None,
                            "tool_call_id": call_id,
                            "tool_name": state.child_name,
                            "parent_call_id": ROOT,
                            "root_call_id": ROOT,
                            "raw_args": json.dumps({"message": query, "blocking": False}),
                            "persist_trace_phases": False,
                            "request_context": _background_child_context(
                                RuntimeContext(
                                    memory_enabled=True, agent_invocation_mode=AgentInvocationMode.DIRECT
                                ).for_child_agent(),
                                task_id=job_id,
                            ).to_payload(),
                            "scoped_history": [],
                            "initial_seq": block + 1,
                            "skip_initial_pending_injection_check": True,
                            "user_turn_started_at": started_at.isoformat(),
                            "depth": 1,
                            "background_auth_mode": "internal_proxy",
                        },
                    ),
                )
                await ConversationService.finalize_run(run.id, status="completed")
    return call_id, job_id


@pytest_asyncio.fixture
async def manager_tree(completion_intent, monkeypatch) -> AsyncIterator[ManagerTree]:
    """Root → background manager → two background leaves, each a real agent with a real relationship."""
    state = completion_intent
    configure_test_internal_proxy(monkeypatch)
    db = await get_database()
    leaf_id = f"manager_leaf_agent_{uuid.uuid4().hex}"
    leaf_name = f"Leaf_{uuid.uuid4().hex[:12]}"
    await AgentCatalogStore(db).create_agent(
        AgentConfig(
            id=leaf_id,
            name=leaf_name,
            is_system_agent=False,
            llm_config={"model": "openai/gpt-5.4"},
        )
    )
    async with db.async_session_factory() as session:
        manager_agent_id = await session.scalar(sa.text("SELECT id FROM agents WHERE name=:n"), {"n": state.child_name})
        await session.execute(
            sa.text("INSERT INTO agent_subagents (parent_id, child_id, archived_at) VALUES (:parent, :child, NULL)"),
            {"parent": manager_agent_id, "child": leaf_id},
        )
        await session.commit()
    manager_call, manager_job = await _create_manager_job(state)
    tree = ManagerTree(state, leaf_name, manager_call, manager_job, BatchJobBackgroundCapacity(1))

    async def provider(**kwargs):
        tools = _tool_names(kwargs)
        text = provider_user_text(kwargs)
        events: list[SimpleNamespace] = []
        if leaf_name in tools:
            tree.manager_inputs.append(kwargs)
            if len(tree.manager_inputs) == 1:
                for index, task in enumerate(FINDINGS):
                    events += _function_call(index, leaf_name, {"message": f"{task}: report", "blocking": False})
            else:
                seen = " ".join(provider_user_text(call) for call in tree.manager_inputs)
                reply = (
                    "MANAGER_FINAL total=33"
                    if all(finding in seen for finding in FINDINGS.values())
                    else "Waiting for my leaves."
                )
                events.append(SimpleNamespace(type="response.output_text.delta", output_index=0, delta=reply))
        elif state.child_name in tools:
            events.append(SimpleNamespace(type="response.output_text.delta", output_index=0, delta="Root noted it."))
        else:
            task = next(name for name in FINDINGS if name in text)
            tree.leaf_tasks.append(task)
            tree.leaf_started.set()
            await tree.leaf_gates[task].wait()
            events.append(SimpleNamespace(type="response.output_text.delta", output_index=0, delta=FINDINGS[task]))

        async def chunks():
            response = SimpleNamespace(
                id=f"resp_manager_{uuid.uuid4().hex}",
                status="completed",
                output=[],
                usage=SimpleNamespace(input_tokens=10, output_tokens=5, total_tokens=15),
            )
            yield SimpleNamespace(type="response.created", response=response)
            for event in events:
                yield event
            yield SimpleNamespace(type="response.completed", response=response)

        return chunks()

    monkeypatch.setattr("agentflow_core.llm.providers.litellm_transport.litellm.aresponses", provider)
    try:
        yield tree
    finally:
        tree.open_gates()
        await drain_background_tasks(timeout=10)
        async with db.async_session_factory() as session:
            await session.execute(
                sa.text("DELETE FROM agent_subagents WHERE child_id=:leaf"),
                {"leaf": leaf_id},
            )
            await session.commit()
        await AgentCatalogStore(db).delete_agent(leaf_id)


async def drive(tree: ManagerTree, until: Callable[[], Awaitable[bool]], *, worker: BatchJobWorker | None = None):
    """Poll one real batch worker (sharing the tree's single slot) until ``until`` holds."""
    owned = worker is None
    worker = worker or BatchJobWorker(tenant=tree.state.tenant, background_capacity=tree.capacity)
    try:
        async with asyncio.timeout(60):
            while not await until():
                await worker.poll()
                set_current_tenant(tree.state.tenant)
                assert await job_status(tree.manager_job) != "failed", (
                    "Manager execution failed before the expected state; see the captured worker diagnostic."
                )
                await asyncio.sleep(0.1)
    finally:
        if owned:
            await worker.shutdown_background_tasks()
        set_current_tenant(tree.state.tenant)
    return worker


async def child_jobs(tree: ManagerTree) -> dict[str, str]:
    async with get_async_session() as session:
        rows = await session.execute(
            sa.text(
                "SELECT id, status FROM batch_jobs WHERE metadata->'config'->>'conversation_id'=:cid "
                "AND metadata->'config'->>'parent_call_id'=:manager AND metadata->>'operation'='sub_agent_async'"
            ),
            {"cid": tree.state.cid, "manager": tree.manager_call},
        )
    return {row.id: row.status for row in rows}


async def notices(tree: ManagerTree) -> dict[str, str | None]:
    """Every child notice part for this tree: its id and the invocation it was delivered to."""
    async with get_async_session() as session:
        rows = await session.execute(
            sa.text(
                "SELECT id, parent_call_id FROM conversation_parts WHERE conversation_id=:cid "
                "AND part_type='user' AND (id LIKE 'msg_bg_%' OR id LIKE 'msg_childmsg_%')"
            ),
            {"cid": tree.state.cid},
        )
    return {row.id: row.parent_call_id for row in rows}


async def job_status(job_id: str) -> str:
    return (await statuses(job_id))[job_id]


async def manager_waiting(tree: ManagerTree) -> bool:
    """Both leaves dispatched, the first one running, and the manager idle with its slot freed."""
    return len(await child_jobs(tree)) == 2 and tree.leaf_started.is_set() and len(tree.manager_inputs) == 2


def notice_count(tree: ManagerTree, finding: str) -> int:
    """How many manager requests delivered one leaf's notice as new input; later requests carry it as history."""
    texts = [provider_user_text(call) for call in tree.manager_inputs]
    assert all(text.count(finding) <= 1 for text in texts)
    return sum(finding in text and finding not in previous for previous, text in zip(["", *texts], texts, strict=False))


async def test_idle_manager_resumes_for_each_child_notice_without_redispatch(manager_tree):
    """Fails if a waiting manager keeps its slot, a nested notice wakes the root, or a notice repeats."""
    tree = manager_tree
    tree.open_gates()

    async def finished() -> bool:
        children = await child_jobs(tree)
        return (
            len(children) == 2
            and set(children.values()) == {"completed"}
            and "MANAGER_FINAL total=33" in await manager_output(tree)
        )

    await drive(tree, finished)
    await drain_background_tasks(timeout=15)

    children = await child_jobs(tree)
    assert sorted(children.values()) == ["completed", "completed"]
    delivered = await notices(tree)
    # Each leaf notice reached the manager's own scope; only the manager's completion reached the root.
    manager_calls = {tree.manager_call, *await manager_successor_calls(tree)}
    assert {f"msg_bg_{child}" for child in children}.issubset(delivered)
    assert all(delivered[f"msg_bg_{child}"] in manager_calls for child in children)
    assert delivered.get(f"msg_bg_{tree.manager_job}") is None
    assert sorted(tree.leaf_tasks) == sorted(FINDINGS)
    for finding in FINDINGS.values():
        assert notice_count(tree, finding) == 1
    assert "MANAGER_FINAL total=33" in await manager_output(tree)
    from agentflow_core.conversations.sub_agent_messaging_service import load_owned_sub_agent_job
    from agentflow_core.tools.runtime_context import build_tool_runtime_context

    manager = await AgentDefinitionStore(await get_database()).get_agent_by_name(tree.state.child_name)
    assert manager is not None
    successors = await manager_successor_calls(tree)
    assert successors
    with bound_scope_partition(tree.state.partition):
        for call_id in successors:
            runtime = build_tool_runtime_context(
                call_id=f"inspect_{call_id}",
                parent_call_id=call_id,
                root_call_id=ROOT,
                conversation_id=tree.state.cid,
                tenant_id=tree.state.tenant,
                user_id=tree.state.owner,
                agent_id=manager.id,
                request_context=RuntimeContext(
                    memory_enabled=False,
                    background_task_id=job_identity.sub_agent_async_job_id(tree.state.cid, call_id),
                ),
            )
            for child_id in children:
                child = await load_owned_sub_agent_job(child_id, runtime, tool_name="get_agent_progress")
                assert child.conversation_task_id == child_id
        latest_attempt = job_identity.sub_agent_async_job_id(tree.state.cid, successors[-1])
        progress = await get_agent_progress(latest_attempt, runtime=parent_control_runtime(tree.state))
        assert (progress["task_id"], progress["status"]) == (tree.manager_job, "completed")
    assert tree.capacity.active_count == 0

    # Retrying a durable notice accepts a continuation of the same recipient, never another child.
    from agentflow_core.agents.delegated_parent import ManagerDelivery, deliver_to_delegated_manager

    child_id = next(iter(children))
    part_id = f"msg_bg_{child_id}"
    async with get_async_session() as session:
        source_config = await session.scalar(
            sa.text("SELECT metadata->'config' FROM batch_jobs WHERE id=:id"), {"id": child_id}
        )
        content = await session.scalar(sa.text("SELECT content FROM conversation_parts WHERE id=:id"), {"id": part_id})

    async def retry_notice():
        return await deliver_to_delegated_manager(
            source_job_id=child_id,
            source_call_id=source_config["tool_call_id"],
            conversation_id=tree.state.cid,
            part_id=part_id,
            content=content,
            message_kind="background_completion",
            tenant_id=tree.state.tenant,
            user_id=tree.state.owner,
        )

    with bound_scope_partition(tree.state.partition):
        assert await retry_notice() is ManagerDelivery.DELIVERED
        async with get_async_session() as session, session.begin():
            await session.execute(
                sa.text("UPDATE conversation_parts SET parent_call_id=:call WHERE id=:id"),
                {"call": source_config["tool_call_id"], "id": part_id},
            )
        try:
            with pytest.raises(ValueError, match="conflicts with its durable identity"):
                await retry_notice()
        finally:
            async with get_async_session() as session, session.begin():
                await session.execute(
                    sa.text("UPDATE conversation_parts SET parent_call_id=:call WHERE id=:id"),
                    {"call": delivered[part_id], "id": part_id},
                )


async def manager_successor_calls(tree: ManagerTree) -> list[str]:
    async with get_async_session() as session:
        rows = await session.execute(
            sa.text(
                "SELECT metadata->'config'->>'tool_call_id' FROM batch_jobs "
                "WHERE metadata->'config'->>'delegation_task_id'=:id"
            ),
            {"id": tree.manager_job},
        )
    return list(rows.scalars())


async def manager_output(tree: ManagerTree) -> str:
    """All completed manager turns, retaining the original invocation's historical result."""
    calls = [tree.manager_call, *await manager_successor_calls(tree)]
    async with get_async_session() as session:
        outputs = await session.execute(
            sa.text(
                "SELECT output_data FROM conversation_parts WHERE conversation_id=:cid "
                "AND call_id=ANY(CAST(:calls AS text[])) AND part_type='sub_agent_response' ORDER BY seq"
            ),
            {"cid": tree.state.cid, "calls": calls},
        )
    return json.dumps(list(outputs.scalars()))


async def test_stopping_an_idle_manager_stops_its_unfinished_subtree(manager_tree, monkeypatch):
    """Stop reaches the subtree and progress reports the conversation, not its completed earlier turn."""
    from agentflow_core.conversations import sub_agent_messaging_service

    tree = manager_tree
    worker = await drive(
        tree,
        lambda: manager_waiting(tree),
        worker=BatchJobWorker(tenant=tree.state.tenant, background_capacity=tree.capacity),
    )
    try:
        # Hold only post-commit dispatch so the pending projection is deterministic.
        dispatch = sub_agent_messaging_service.schedule_subtree_cancellation
        dispatches = []
        monkeypatch.setattr(
            sub_agent_messaging_service,
            "schedule_subtree_cancellation",
            lambda *args, **kwargs: dispatches.append(lambda: dispatch(*args, **kwargs)),
        )
        result = await stop(tree.state, tree.manager_job)
        assert (result["stopped"], result["status"]) == (True, "cancellation_requested")
        with bound_scope_partition(tree.state.partition):
            pending = await get_agent_progress(tree.manager_job, runtime=parent_control_runtime(tree.state))
        assert pending["status"] == "cancellation_requested"
        assert pending["confirmed"] is False
        (resume,) = dispatches
        resume()

        async def settled() -> bool:
            children = await child_jobs(tree)
            return (
                await job_status(tree.manager_job) == "completed"
                and set(children.values()) == {"cancelled"}
                and await subtree_jobs(tree.state, tree.manager_call) == ["completed"]
            )

        await drive(tree, settled, worker=worker)
        with bound_scope_partition(tree.state.partition):
            stopped = await get_agent_progress(tree.manager_job, runtime=parent_control_runtime(tree.state))
        assert stopped["status"] == "cancelled"
        assert stopped["confirmed"] is True
    finally:
        await worker.shutdown_background_tasks()
    await drain_background_tasks(timeout=15)

    assert len(tree.manager_inputs) == 2
    assert all(owner is None for owner in (await notices(tree)).values())
    assert tree.capacity.active_count == 0


async def progress(tree: ManagerTree) -> dict:
    with bound_scope_partition(tree.state.partition):
        return await get_agent_progress(tree.manager_job, runtime=parent_control_runtime(tree.state))


async def test_idle_manager_stop_is_unconfirmed_until_its_running_child_halts(manager_tree, monkeypatch):
    """Fails when cancelled child rows alone confirm a Stop that has not signalled the running child yet."""
    tree = manager_tree
    worker = await drive(
        tree,
        lambda: manager_waiting(tree),
        worker=BatchJobWorker(tenant=tree.state.tenant, background_capacity=tree.capacity),
    )
    signalling, release = asyncio.Event(), asyncio.Event()
    deliver = subtree_cancellation.deliver_call_cancellation

    async def held_delivery(*args, **kwargs):
        signalling.set()
        await release.wait()
        return await deliver(*args, **kwargs)

    monkeypatch.setattr(subtree_cancellation, "deliver_call_cancellation", held_delivery)
    stopping = {
        "status": "cancellation_requested",
        "confirmed": False,
        "note": "Stop is recorded; unfinished work is stopping.",
    }
    try:
        await stop(tree.state, tree.manager_job)
        await asyncio.wait_for(signalling.wait(), timeout=30)
        children = await child_jobs(tree)
        assert set(children.values()) == {"cancelled"}
        assert [await is_call_active(child) for child in children].count(True) == 1

        assert await progress(tree) == {
            "task_id": tree.manager_job,
            "tool_name": tree.state.child_name,
            **stopping,
        }
        assert await stop(tree.state, tree.manager_job) == {"task_id": tree.manager_job, "stopped": True, **stopping}

        release.set()

        async def stop_succeeded() -> bool:
            return await subtree_jobs(tree.state, tree.manager_call) == ["completed"]

        await drive(tree, stop_succeeded, worker=worker)
        assert not any([await is_call_active(child) for child in children])
        stopped = await progress(tree)
        assert (stopped["status"], stopped["confirmed"]) == ("cancelled", True)
        assert stopped["summary_mode"] == "recorded_partial"
        assert (await stop(tree.state, tree.manager_job))["stopped"] is False
    finally:
        release.set()
        await worker.shutdown_background_tasks()


async def test_failed_idle_manager_stop_is_reported_as_unconfirmed(manager_tree, monkeypatch):
    """Fails when a Stop job that ran out of retries reads as confirmed, or as still stopping."""
    tree = manager_tree
    worker = await drive(
        tree,
        lambda: manager_waiting(tree),
        worker=BatchJobWorker(tenant=tree.state.tenant, background_capacity=tree.capacity),
    )

    async def broken_delivery(*_args, **_kwargs):
        raise RuntimeError("signal transport is broken")

    monkeypatch.setattr(subtree_cancellation, "deliver_call_cancellation", broken_delivery)
    monkeypatch.setattr(internal_wake_jobs, "INTERNAL_WAKE_RETRY_BACKOFF_SECONDS", 0.001)
    unconfirmed = {
        "status": "cancellation_requested",
        "confirmed": False,
        "note": "The stop could not be confirmed; some of the work may still be running.",
    }
    # The running child keeps the tree's only slot, so the Stop's retries need a worker with its own.
    stop_worker = BatchJobWorker(tenant=tree.state.tenant, background_capacity=BatchJobBackgroundCapacity(1))
    try:
        await stop(tree.state, tree.manager_job)

        async def stop_failed() -> bool:
            return await subtree_jobs(tree.state, tree.manager_call) == ["failed"]

        await drive(tree, stop_failed, worker=stop_worker)
        children = await child_jobs(tree)
        assert set(children.values()) == {"cancelled"}
        assert [await is_call_active(child) for child in children].count(True) == 1

        assert await progress(tree) == {
            "task_id": tree.manager_job,
            "tool_name": tree.state.child_name,
            **unconfirmed,
        }
        assert await stop(tree.state, tree.manager_job) == {
            "task_id": tree.manager_job,
            "stopped": True,
            **unconfirmed,
        }
    finally:
        await stop_worker.shutdown_background_tasks()
        await worker.shutdown_background_tasks()


async def manager_claim(tree: ManagerTree) -> tuple[str, int]:
    async with get_async_session() as session:
        row = (
            await session.execute(
                sa.text("SELECT status, claim_generation FROM batch_jobs WHERE id=:id"), {"id": tree.manager_job}
            )
        ).one()
    return row.status, row.claim_generation


@pytest.mark.parametrize("committed_final", [True, False], ids=["committed-final", "interrupted-fragment"])
async def test_reclaimed_child_reuses_only_a_committed_final_answer(
    completion_intent, monkeypatch, committed_final, litellm_chat_transport
):
    """Reuse a committed final answer, but never finish with an interrupted streamed candidate.

    A saved final avoids another paid request, including on Anthropic where an
    assistant-ending request is invalid. A fragment remains durable evidence
    while recovery asks the model to finish the invocation.
    """
    from agentflow_core.workers import background_execution as processor

    state = completion_intent
    configure_test_internal_proxy(monkeypatch)
    manager_call, manager_job = await _create_manager_job(state)
    provider_requests: list[dict] = []

    async def provider(**kwargs):
        if state.child_name in _tool_names(kwargs):
            reply = "Root noted it."
        else:
            provider_requests.append(kwargs)
            if len(provider_requests) > (1 if committed_final else 2):
                raise AssertionError("the reclaimed child repeated committed work")
            reply = "SAVED FINAL ANSWER"
        events = [SimpleNamespace(type="response.output_text.delta", output_index=0, delta=reply)]

        async def chunks():
            response = SimpleNamespace(
                id=f"resp_saved_{uuid.uuid4().hex}",
                status="completed",
                output=[],
                usage=SimpleNamespace(input_tokens=10, output_tokens=5, total_tokens=15),
            )
            yield SimpleNamespace(type="response.created", response=response)
            for event in events:
                yield event
            yield SimpleNamespace(type="response.completed", response=response)

        return chunks()

    async def unexpected_completion(**_kwargs):
        raise AssertionError("the reclaimed child called its model again")

    monkeypatch.setattr("agentflow_core.llm.providers.litellm_transport.litellm.aresponses", provider)
    monkeypatch.setattr("agentflow_core.llm.providers.litellm_transport.litellm.acompletion", unexpected_completion)
    original_await_result = processor.await_background_runner_result
    lost_once: list[bool] = []

    async def lose_worker_after_the_answer(**kwargs):
        result = await original_await_result(**kwargs)
        if not lost_once:
            lost_once.append(True)
            # The worker dies after the child saved its answer and before the job reached a terminal state.
            raise asyncio.CancelledError
        return result

    monkeypatch.setattr(processor, "await_background_runner_result", lose_worker_after_the_answer)
    tree = ManagerTree(state, "", manager_call, manager_job, BatchJobBackgroundCapacity(1))
    worker = BatchJobWorker(tenant=state.tenant, background_capacity=tree.capacity)
    try:

        async def lost() -> bool:
            return bool(lost_once) and tree.capacity.active_count == 0

        # Dispatch once, then wait without another poll: shutdown deliberately
        # makes the dead claim eligible, so polling could reclaim it before the
        # test has established the interrupted persistence state.
        await worker.poll()
        async with asyncio.timeout(30):
            while not await lost():
                await asyncio.sleep(0.01)
        set_current_tenant(state.tenant)
        assert await manager_claim(tree) == ("processing", 1)
        async with get_async_session() as session:
            child_id = await session.scalar(sa.text("SELECT id FROM agents WHERE name=:n"), {"n": state.child_name})
            if not committed_final:
                # A dead worker can leave its streamed candidate before the
                # final completion checkpoint. Keep that evidence persisted.
                changed = await session.execute(
                    sa.text("""UPDATE conversation_parts
                        SET content='UNFINISHED FRAGMENT', status='streaming',
                            extra_metadata=extra_metadata-'final_response'
                        WHERE conversation_id=:cid AND parent_call_id=:call
                            AND part_type='agent_text' AND extra_metadata->>'final_response'='true'
                        RETURNING id"""),
                    {"cid": state.cid, "call": manager_call},
                )
                assert len(changed.all()) == 1
            await session.execute(
                sa.text("UPDATE batch_jobs SET lease_expires_at=NOW()-INTERVAL '1 second' WHERE id=:id"),
                {"id": manager_job},
            )
            await session.commit()
        # The reclaimed attempt runs on an Anthropic model, which rejects a request ending in an assistant message.
        anthropic_model = "anthropic/claude-haiku-4-5-20251001"
        use_tenant_model_policy(monkeypatch, platform_model_policy(enabled={"openai/gpt-5.4", anthropic_model}))
        use_platform_provider_keys(monkeypatch, "OPENAI_API_KEY", "ANTHROPIC_API_KEY")
        if committed_final:
            await AgentCatalogStore(await get_database()).update_agent(
                child_id, {"llm_config": {"model": anthropic_model}}
            )

        async def finished() -> bool:
            return await job_status(manager_job) == "completed"

        await drive(tree, finished, worker=worker)
    finally:
        await worker.shutdown_background_tasks()
    await drain_background_tasks(timeout=15)

    assert len(provider_requests) == (1 if committed_final else 2)
    if not committed_final:
        assert "UNFINISHED FRAGMENT" not in json.dumps(provider_requests[-1]["input"])
        async with get_async_session() as session:
            assert (
                await session.scalar(
                    sa.text("""SELECT count(*) FROM conversation_parts WHERE conversation_id=:cid
                    AND parent_call_id=:call AND content='UNFINISHED FRAGMENT' AND status='streaming'"""),
                    {"cid": state.cid, "call": manager_call},
                )
                == 1
            )
    assert (await manager_claim(tree))[1] == 2
    assert "SAVED FINAL ANSWER" in await manager_output(tree)


async def test_reclaimed_child_cannot_restart_its_admitted_model_round_budget(
    funded_agent_runtime, monkeypatch, litellm_chat_transport
):
    """A dead worker must not give a child another full tool/model budget after its committed tool rounds."""
    from tests.integration.conftest import assign_calculator

    state = funded_agent_runtime
    configure_test_internal_proxy(monkeypatch)
    db = await get_database()
    child = await AgentDefinitionStore(db).get_agent_by_name(state.child_name)
    assert child is not None
    await AgentCatalogStore(db).update_agent(child.id, {"max_turns": 2})
    await assign_calculator(child.id)
    child_call, child_job = await _create_manager_job(state)
    model_rounds, forced_rounds = [], []
    crashed = asyncio.Event()

    async def provider(**kwargs):
        tools = _tool_names(kwargs)
        if state.child_name in tools:
            events = [SimpleNamespace(type="response.output_text.delta", output_index=0, delta="Root noted it.")]
        elif "calculator" in tools and kwargs.get("tool_choice") != "none":
            model_rounds.append(kwargs)
            events = _function_call(0, "calculator", {"number1": 6, "number2": 7, "operator": "*"})
        else:
            if "calculator" in tools and not crashed.is_set():
                # The worker dies after the child's second tool round, before its forced final round.
                crashed.set()
                raise asyncio.CancelledError
            forced_rounds.append(kwargs)
            events = [
                SimpleNamespace(type="response.output_text.delta", output_index=0, delta="The calculation is 42.")
            ]

        async def chunks():
            response = SimpleNamespace(
                id=f"resp_budget_{uuid.uuid4().hex}",
                status="completed",
                output=[],
                usage=SimpleNamespace(input_tokens=10, output_tokens=5, total_tokens=15),
            )
            yield SimpleNamespace(type="response.created", response=response)
            for event in events:
                yield event
            yield SimpleNamespace(type="response.completed", response=response)

        return chunks()

    monkeypatch.setattr("agentflow_core.llm.providers.litellm_transport.litellm.aresponses", provider)
    capacity = BatchJobBackgroundCapacity(1)
    worker = BatchJobWorker(tenant=state.tenant, background_capacity=capacity)
    try:
        await worker.poll()
        async with asyncio.timeout(15):
            while not crashed.is_set() or capacity.active_count:
                await asyncio.sleep(0.01)
        set_current_tenant(state.tenant)
        assert len(model_rounds) == 2 and forced_rounds == []
        async with get_async_session() as session, session.begin():
            expired = await session.execute(
                sa.text(
                    "UPDATE batch_jobs SET lease_expires_at=clock_timestamp()-INTERVAL '1 second' "
                    "WHERE id=:id AND status='processing' AND claim_generation=1 RETURNING id"
                ),
                {"id": child_job},
            )
            assert expired.scalar_one() == child_job
        assert await async_job_recovery.recover_stale_async_jobs(tenant_id=state.tenant) == 1
        async with asyncio.timeout(15):
            while await job_status(child_job) not in {"completed", "failed"}:
                await worker.poll()
                await asyncio.sleep(0.05)
    finally:
        await worker.shutdown_background_tasks()
    set_current_tenant(state.tenant)
    assert len(model_rounds) == 2, "reclaim reset the admitted model/tool budget"
    assert len(forced_rounds) == 1
    assert await job_status(child_job) == "failed"
    async with get_async_session() as session:
        saved = await session.scalar(
            sa.text("SELECT metadata #> '{config,delegated_turn_checkpoint}' FROM batch_jobs WHERE id=:id"),
            {"id": child_job},
        )
    assert saved["executing_agent_id"] == child.id
    assert (saved["budget"]["base_max_turns"], saved["budget"]["turn"]) == (2, 2)
