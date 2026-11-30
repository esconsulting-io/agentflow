"""Whole-tree operation bounds, with real sub-agent dispatch and tool workers."""

from __future__ import annotations

import asyncio
import json
from uuid import uuid4

import pytest

from config import settings
from framework import ToolRuntimeContext
from framework.agents import tool_executor as executor_module
from framework.agents.sub_agent import SubAgent
from framework.agents.tool_executor import ToolExecutor
from framework.context.tool_context import clear_context
from framework.execution import tool_concurrency as capacity
from framework.execution.runtime_context import RuntimeContext
from framework.models.executable import Event, EventType, ExecutionContext
from framework.services.question_manager import QuestionManager
from framework.tools.runtime_context import build_tool_runtime_context
from framework.tools.tool import Tool
from tests.fixtures.principals import canonical_test_user_id, set_full_context_fixture
from tests.fixtures.tenant_model_policy import platform_model_policy, use_tenant_model_policy
from tools.internal import ask_question as ask_question_module


@pytest.fixture(autouse=True)
def _local_capacity(monkeypatch):
    monkeypatch.setattr(settings, "REDIS_URL", None)
    monkeypatch.setattr(settings, "TOOL_ROOT_CONCURRENCY_LIMIT", 2)
    monkeypatch.setattr(settings, "TOOL_TENANT_CONCURRENCY_LIMIT", 3)
    use_tenant_model_policy(
        monkeypatch, platform_model_policy(enabled={"openai/gpt-5.4", "openai/gpt-5.4-mini"}), tenant_id="tenant-a"
    )
    set_full_context_fixture(None, "tenant-a", "concurrency-user")
    yield
    clear_context()


def _call(name: str, arguments: dict[str, object]) -> dict[str, object]:
    return {"id": str(uuid4()), "type": "function", "function": {"name": name, "arguments": json.dumps(arguments)}}


async def _run_tool(
    instance: Tool, root: str, *, tenant: str = "tenant-a", token: asyncio.Event | None = None
) -> list[Event]:
    return [
        event
        async for event in instance.run(
            "{}",
            runtime=build_tool_runtime_context(
                call_id=str(uuid4()), root_call_id=root, tenant_id=tenant, cancellation_token=token
            ),
        )
    ]


def _assert_success(events: list[Event]) -> None:
    assert not [event.content for event in events if event.type == EventType.ERROR]
    assert any(event.type == EventType.END for event in events)


class _Branch(SubAgent):
    def __init__(self, name: str, operation: Tool):
        super().__init__(name=name, description="Run three independent operations")
        self.register_tool(operation)

    async def _do(self, _input: str, context: ExecutionContext, **_kwargs):
        executor = ToolExecutor(
            tool_manager=self.tool_manager, memory_manager=self.memory_manager, agent_name=self.name
        )
        async for event in executor.execute(
            tool_calls=[_call("operation", {}) for _ in range(3)],
            context=context,
            content="",
            request_context=RuntimeContext(memory_enabled=False),
        ):
            yield event
        yield Event.delta(
            call_id=context.call_id,
            parent_call_id=context.parent_call_id,
            root_call_id=context.root_call_id,
            content="three operations completed",
        )


@pytest.mark.asyncio
async def test_nested_delegations_share_capacity_and_all_results_reach_the_parent(monkeypatch):
    active = peak = completed = 0
    two_entered = asyncio.Event()
    release = asyncio.Event()

    async def operation() -> dict[str, str]:
        nonlocal active, peak, completed
        active += 1
        peak = max(peak, active)
        if active == 2:
            two_entered.set()
        try:
            await release.wait()
            # Keep completion asynchronous so queued siblings can overlap.
            await asyncio.sleep(0)
            completed += 1
            return {"status": "operation_completed"}
        finally:
            active -= 1

    operation_tool = Tool(
        name="operation", description="An observable I/O operation", func=operation, auth="service", parallel_safe=True
    )
    parent = SubAgent(name="Parent", description="Coordinate two branches")
    for name in ("FirstBranch", "SecondBranch"):
        parent.register_sub_agent(_Branch(name, operation_tool))
    executor = ToolExecutor(
        tool_manager=parent.tool_manager, memory_manager=parent.memory_manager, agent_name=parent.name
    )
    context = ExecutionContext(call_id=str(uuid4()), cancellation_token=asyncio.Event(), verbose=True)

    async def run_tree():
        return [
            event
            async for event in executor.execute(
                tool_calls=[_call(name, {"message": "Run the operations"}) for name in ("FirstBranch", "SecondBranch")],
                context=context,
                content="",
                request_context=RuntimeContext(memory_enabled=False),
            )
        ]

    task = asyncio.create_task(run_tree())
    started = asyncio.create_task(two_entered.wait())
    try:
        done, _ = await asyncio.wait({task, started}, timeout=5, return_when=asyncio.FIRST_COMPLETED)
        if task in done:
            _assert_success(task.result())
        assert started in done, "Delegated tools never reached their operation bodies"
        release.set()
        started.cancel()
        events = await asyncio.wait_for(task, timeout=5)
    finally:
        release.set()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    _assert_success(events)
    assert completed == 6
    assert peak == 2
    assert active == 0
    results = [message for message in context.conversation_history if message["role"] == "tool"]
    assert len(results) == 2
    assert all("three operations completed" in message["content"] for message in results)


@pytest.mark.asyncio
async def test_user_question_wait_does_not_block_child_work_with_only_one_operation_slot(monkeypatch):
    monkeypatch.setattr(settings, "TOOL_ROOT_CONCURRENCY_LIMIT", 1)
    monkeypatch.setattr(settings, "TOOL_TENANT_CONCURRENCY_LIMIT", 1)
    root = str(uuid4())

    async def child() -> str:
        return "child answered"

    child_tool = Tool(name="child", description="Produce the answer", func=child, auth="internal")
    manager = QuestionManager()
    monkeypatch.setattr(ask_question_module, "get_question_manager", lambda: manager)
    question_id = asyncio.get_running_loop().create_future()
    user_id = canonical_test_user_id("concurrency-user")

    async def ask():
        events = []
        async for event in ask_question_module.ask_question.get().run(
            json.dumps({"questions": [{"id": "decision", "prompt": "Which option?", "allow_freeform": True}]}),
            runtime=build_tool_runtime_context(
                call_id=str(uuid4()),
                root_call_id=root,
                tenant_id="tenant-a",
                user_id=user_id,
                request_context=RuntimeContext(memory_enabled=False, interactive_client=True),
            ),
        ):
            events.append(event)
            if event.type == EventType.QUESTION_REQUIRED:
                question_id.set_result(event.content["id"])
        return events

    task = asyncio.create_task(ask())
    try:
        request_id = await asyncio.wait_for(question_id, timeout=5)
        events = await asyncio.wait_for(_run_tool(child_tool, root), timeout=5)
        _assert_success(events)
        assert next(event.content["result"] for event in events if event.type == EventType.END) == "child answered"
        assert not task.done()
        assert await manager.respond_to_question(request_id=request_id, responder=user_id, answers={"decision": "A"})
        question_events = await asyncio.wait_for(task, timeout=5)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    _assert_success(question_events)
    answered = [event.content for event in question_events if event.type == EventType.QUESTION_ANSWERED]
    assert answered[0]["answers"] == {"decision": "A"}


@pytest.mark.asyncio
async def test_queued_cancellation_never_starts_the_operation_or_leaks_capacity(monkeypatch):
    monkeypatch.setattr(settings, "TOOL_ROOT_CONCURRENCY_LIMIT", 1)
    entered = asyncio.Event()
    release = asyncio.Event()
    calls = 0

    async def operation() -> str:
        nonlocal calls
        calls += 1
        entered.set()
        await release.wait()
        return "finished"

    instance = Tool(name="operation", description="Wait for release", func=operation, auth="internal")
    root = str(uuid4())
    first = asyncio.create_task(_run_tool(instance, root))
    await asyncio.wait_for(entered.wait(), timeout=5)
    token = asyncio.Event()
    queued = asyncio.Event()
    acquire = capacity._LocalPool.acquire

    async def observe_acquire(pool, slot):
        queued.set()
        await acquire(pool, slot)

    monkeypatch.setattr(capacity._LocalPool, "acquire", observe_acquire)
    second = asyncio.create_task(_run_tool(instance, root, token=token))
    third = None
    try:
        await asyncio.wait_for(queued.wait(), timeout=5)
        third = asyncio.create_task(_run_tool(instance, root))
        token.set()
        events = await asyncio.wait_for(second, timeout=5)
        assert calls == 1
    finally:
        release.set()
        second.cancel()
        await asyncio.gather(second, return_exceptions=True)
        _assert_success(await asyncio.wait_for(first, timeout=5))
        if third is not None:
            _assert_success(await asyncio.wait_for(third, timeout=5))
    cancelled = [event for event in events if event.type == EventType.END]
    assert cancelled[-1].metadata.additional_data["terminal_outcome"] == "user_stopped"
    assert calls == 2


@pytest.mark.asyncio
async def test_local_tenant_capacity_is_shared_between_roots_and_isolates_other_tenants(monkeypatch):
    monkeypatch.setattr(settings, "TOOL_TENANT_CONCURRENCY_LIMIT", 1)
    first_entered = asyncio.Event()
    other_tenant_entered = asyncio.Event()
    release = asyncio.Event()
    same_tenant_calls = 0

    async def operation(*, runtime: ToolRuntimeContext) -> str:
        nonlocal same_tenant_calls
        if runtime.identity.tenant_id == "tenant-a":
            same_tenant_calls += 1
            first_entered.set()
        else:
            other_tenant_entered.set()
        await release.wait()
        return "finished"

    instance = Tool(name="operation", description="Observe tenant admission", func=operation, auth="service")
    first = asyncio.create_task(_run_tool(instance, str(uuid4())))
    await asyncio.wait_for(first_entered.wait(), timeout=5)
    second = asyncio.create_task(_run_tool(instance, str(uuid4())))
    independent = asyncio.create_task(_run_tool(instance, str(uuid4()), tenant="tenant-b"))
    try:
        await asyncio.wait_for(other_tenant_entered.wait(), timeout=5)
        assert same_tenant_calls == 1
    finally:
        release.set()
        results = await asyncio.wait_for(asyncio.gather(first, second, independent), timeout=5)
    for events in results:
        _assert_success(events)
    assert same_tenant_calls == 2


@pytest.mark.asyncio
async def test_sub_agent_watchdog_allows_a_descendants_capacity_wait(monkeypatch):
    monkeypatch.setattr(settings, "TOOL_ROOT_CONCURRENCY_LIMIT", 1)
    monkeypatch.setattr(settings, "TOOL_CONCURRENCY_WAIT_SECONDS", 600)
    root = str(uuid4())
    occupied, queued, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    calls = 0

    async def operation() -> str:
        nonlocal calls
        calls += 1
        return "completed"

    async def occupy():
        async with capacity.tool_operation_slot(
            tenant_id="tenant-a", root_call_id=root, call_id=str(uuid4()), tool_name="holder", cancellation_token=None
        ):
            occupied.set()
            await release.wait()

    holder = asyncio.create_task(occupy())
    await asyncio.wait_for(occupied.wait(), timeout=5)
    acquire = capacity._LocalPool.acquire

    async def observe_acquire(pool, slot):
        queued.set()
        await acquire(pool, slot)

    monkeypatch.setattr(capacity._LocalPool, "acquire", observe_acquire)
    parent = SubAgent(name="Parent", description="Delegate the operation")
    child = _Branch("Child", Tool(name="operation", description="Finish", func=operation, auth="service"))
    parent.register_sub_agent(child)
    call = _call(child.name, {"message": "Run the operations"})
    original_wait = executor_module.await_with_cancellation

    async def virtual_timer(awaitable, *, cancellation_token, call_id, timeout=None):
        if call_id != call["id"] or timeout is None:
            return await original_wait(
                awaitable, cancellation_token=cancellation_token, call_id=call_id, timeout=timeout
            )
        pending = asyncio.ensure_future(awaitable)
        waiting = asyncio.create_task(queued.wait())
        try:
            done, _ = await asyncio.wait({pending, waiting}, return_when=asyncio.FIRST_COMPLETED)
            if pending in done:
                return pending.result()
            # Advance the timer only once the real child tool is queued. The
            # old parent watchdog expires before this allowed admission wait;
            # a sufficient deadline lets the occupied slot become free.
            if timeout < settings.TOOL_CONCURRENCY_WAIT_SECONDS:
                raise TimeoutError
            release.set()
            return await pending
        finally:
            waiting.cancel()
            if not pending.done():
                pending.cancel()
            await asyncio.gather(pending, waiting, return_exceptions=True)

    monkeypatch.setattr(executor_module, "await_with_cancellation", virtual_timer)
    executor = ToolExecutor(
        tool_manager=parent.tool_manager, memory_manager=parent.memory_manager, agent_name=parent.name
    )
    context = ExecutionContext(
        call_id=root,
        tenant_id="tenant-a",
        user_id=canonical_test_user_id("concurrency-user"),
        cancellation_token=asyncio.Event(),
        verbose=True,
    )

    async def run():
        return [
            event
            async for event in executor.execute(
                tool_calls=[call], context=context, content="", request_context=RuntimeContext(memory_enabled=False)
            )
        ]

    try:
        events = await asyncio.wait_for(run(), timeout=10)
    finally:
        release.set()
        await asyncio.wait_for(holder, timeout=5)
    _assert_success(events)
    assert calls == 3
    assert "three operations completed" in context.conversation_history[-1]["content"]


@pytest.mark.asyncio
async def test_production_missing_redis_cannot_start_a_locally_admitted_tool(monkeypatch):
    from framework.exceptions import ToolError

    monkeypatch.setattr(settings.settings, "ENVIRONMENT", "production")
    with pytest.raises(ToolError) as rejected:
        async with capacity.tool_operation_slot(
            tenant_id="tenant-a",
            root_call_id=str(uuid4()),
            call_id=str(uuid4()),
            tool_name="operation",
            cancellation_token=None,
        ):
            pytest.fail("Tool started without shared admission")
    assert rejected.value.error_type == "TOOL_CAPACITY_UNAVAILABLE"
    assert rejected.value.is_retryable is True


async def test_safe_read_groups_surround_ordered_mutations_without_blocking_coordination():
    value = 0
    readers = writers = 0
    reads_ready, release_reads, mutations_done = asyncio.Event(), asyncio.Event(), asyncio.Event()
    observed = {}
    writes = []

    async def read(label: str) -> int:
        nonlocal readers
        assert writers == 0
        readers += 1
        try:
            if label != "after":
                if readers == 2:
                    reads_ready.set()
                await release_reads.wait()
            observed[label] = value
            return value
        finally:
            readers -= 1

    async def mutate(label: str) -> int:
        nonlocal value, writers
        assert readers == 0 and writers == 0
        writers += 1
        try:
            previous = value
            await asyncio.sleep(0)
            value = previous + 1
            writes.append(label)
            if value == 2:
                mutations_done.set()
            return value
        finally:
            writers -= 1

    async def coordinate() -> str:
        await mutations_done.wait()
        return "observed completion"

    parent = SubAgent(name="OrderedCalls", description="Read and update state")
    for instance in (
        Tool(name="read", description="Read a value", func=read, auth="service", parallel_safe=True),
        Tool(name="mutate", description="Change a value", func=mutate, auth="service"),
        Tool(
            name="coordinate",
            description="Wait for completion",
            func=coordinate,
            auth="service",
            concurrency="coordination",
        ),
    ):
        parent.register_tool(instance)
    executor = ToolExecutor(
        tool_manager=parent.tool_manager, memory_manager=parent.memory_manager, agent_name=parent.name
    )
    root = str(uuid4())
    context = ExecutionContext(call_id=root, root_call_id=root, cancellation_token=asyncio.Event(), verbose=True)
    calls = [
        _call("coordinate", {}),
        _call("read", {"label": "first"}),
        _call("read", {"label": "second"}),
        _call("mutate", {"label": "one"}),
        _call("mutate", {"label": "two"}),
        _call("read", {"label": "after"}),
    ]

    async def dispatch():
        return [event async for event in executor.execute(tool_calls=calls, context=context)]

    task = asyncio.create_task(dispatch())
    ready = asyncio.create_task(reads_ready.wait())
    try:
        done, _ = await asyncio.wait({task, ready}, timeout=5, return_when=asyncio.FIRST_COMPLETED)
        if task in done:
            _assert_success(task.result())
        assert ready in done, "The safe reads did not overlap"
        assert writes == []
        release_reads.set()
        events = await asyncio.wait_for(task, timeout=5)
    finally:
        release_reads.set()
        mutations_done.set()
        if not task.done():
            task.cancel()
        ready.cancel()
        await asyncio.gather(task, ready, return_exceptions=True)
    _assert_success(events)
    assert observed == {"first": 0, "second": 0, "after": 2}
    assert writes == ["one", "two"] and value == 2
    assert len([message for message in context.conversation_history if message["role"] == "tool"]) == 6


async def test_independent_tool_runners_cannot_overlap_undeclared_mutations():
    value = active = peak = 0

    async def mutate() -> int:
        nonlocal value, active, peak
        active += 1
        peak = max(peak, active)
        try:
            previous = value
            await asyncio.sleep(0)
            value = previous + 1
            return value
        finally:
            active -= 1

    instance = Tool(name="mutate", description="Mutate state", func=mutate, auth="service", supports_async=True)
    root = str(uuid4())
    results = await asyncio.wait_for(asyncio.gather(*(_run_tool(instance, root) for _ in range(3))), timeout=5)
    for events in results:
        _assert_success(events)
    assert value == 3 and peak == 1 and active == 0
