"""Every conversation writer emits seqs only from a block it owns.

Real background children on a disposable, bootstrapped tenant: the root agent
and ``ResearchAgent`` run their production turn loops, background children run
on an in-process ``BatchJobWorker``, child-to-parent wakes and completion
follow-ups run through the outbox, and the only stand-in is the model provider,
served over HTTP by a scripted Anthropic Messages endpoint.

The contracts pinned here:

- a dispatching parent never writes inside a child's reserved block, whether
  siblings are dispatched in one batch or in separate turns;
- ``message_sub_agent(send_and_wait)`` receives the reply a child writes after
  consuming the parent's message inline in ``message_parent(send_and_wait)``;
- a child's reply orders after the parent message it answers, whether the
  message was consumed inline or injected at a turn boundary;
- a duplicate part seq fails loudly instead of being silently re-sequenced.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable, Iterator
from dataclasses import dataclass, field
import json
import logging
import re
from typing import Any
import uuid

from aiohttp import web
import pytest
import pytest_asyncio
from sqlalchemy.exc import IntegrityError

from framework.bootstrap.tenant_bootstrap import bootstrap_tenant
from framework.database.base import AGENT_TEXT_PART_TYPE, ConversationPartData
from framework.database.connection import _tenant_database_registry, get_database, tenant_context
from framework.database.tenant_provisioning import TenantProvisioner
from framework.services.conversation_service import ConversationService
from framework.services.execution_service import ExecutionService
from framework.services.root_agent_follow_up_service import trigger_agent_follow_up
from framework.services.tenant_llm_service import get_tenant_llm_service
from framework.utils.async_tasks import drain_background_tasks
from framework.workers.batch_worker import BatchJobWorker
from tests.fixtures.principals import set_full_context_fixture

pytestmark = [pytest.mark.integration, pytest.mark.sub_agents]

_MODEL = "anthropic/claude-haiku-4-5-20251001"
_SCRIPTED_AGENTS = ("MainAgent", "ResearchAgent")
_BLOCK_SIZE = ConversationService.DEFAULT_SEQ_BLOCK_SIZE
_SETTLE_TIMEOUT_SECONDS = 120.0
_TASK_ID_RE = re.compile(r'task_id="([^"]+)"')


@dataclass(frozen=True)
class ToolUse:
    name: str
    input: dict[str, Any]


@dataclass(frozen=True)
class ProviderCall:
    """One Messages API request, reduced to what a script decides on."""

    tool_names: frozenset[str]
    messages: list[dict[str, Any]]

    @property
    def is_child(self) -> bool:
        return "message_parent" in self.tool_names

    def _tool_names_by_id(self) -> dict[str, str]:
        names: dict[str, str] = {}
        for message in self.messages:
            content = message.get("content")
            if message.get("role") != "assistant" or not isinstance(content, list):
                continue
            for block in content:
                if block.get("type") == "tool_use":
                    names[block["id"]] = block["name"]
        return names

    @property
    def follows_own_reply(self) -> bool:
        """The agent continued after its own text reply (no new user input)."""
        return self.messages[-1]["role"] == "assistant"

    def last_user_text(self) -> str:
        last = self.messages[-1]
        return _block_text(last["content"]) if last["role"] == "user" else ""

    def last_tool_results(self) -> dict[str, str]:
        """Tool name -> result text for the tool results in the final user message."""
        last = self.messages[-1]
        content = last.get("content")
        if last["role"] != "user" or not isinstance(content, list):
            return {}
        names = self._tool_names_by_id()
        return {
            names[block["tool_use_id"]]: _block_text(block.get("content"))
            for block in content
            if block.get("type") == "tool_result"
        }


def _block_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    parts: list[str] = []
    for block in content:
        if block.get("type") == "text":
            parts.append(block["text"])
        elif block.get("type") == "tool_result":
            parts.append(_block_text(block.get("content")))
    return "\n".join(parts)


@dataclass
class ScriptedAnthropic:
    """A local Anthropic Messages endpoint whose replies come from a test script."""

    script: Callable[[ProviderCall], Any]
    tenant: str
    concurrent_writes: list[str] = field(default_factory=list)
    script_errors: list[str] = field(default_factory=list)
    conversation_id: str | None = None

    async def handle(self, request: web.Request) -> web.StreamResponse:
        body = await request.json()
        call = ProviderCall(
            tool_names=frozenset(tool["name"] for tool in body.get("tools", [])),
            messages=body["messages"],
        )
        if self.conversation_id is not None:
            # Another writer reserves and persists a row while the calling
            # agent is mid-run, as a child message, a wake or an artifact
            # event would. The agent's next rows must still come from a block
            # it owns, so they can never land on this one.
            part_id = f"concurrent_{uuid.uuid4().hex[:12]}"
            async with tenant_context(self.tenant):
                await ConversationService.add_system_event_part(
                    conversation_id=self.conversation_id,
                    content="concurrent writer",
                    part_id=part_id,
                    parent_call_id="concurrent_writer_scope",
                )
            self.concurrent_writes.append(part_id)
        try:
            reply = self.script(call)
            blocks = await reply if asyncio.iscoroutine(reply) else reply
        except Exception as exc:  # noqa: BLE001 - surfaced by SeqHarness.assert_clean, not as an opaque 500
            self.script_errors.append(f"{type(exc).__name__}: {exc}")
            raise
        response = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        await response.prepare(request)

        async def send(event: str, data: dict[str, Any]) -> None:
            await response.write(f"event: {event}\ndata: {json.dumps(data)}\n\n".encode())

        await send(
            "message_start",
            {
                "type": "message_start",
                "message": {
                    "id": f"msg_{uuid.uuid4().hex[:12]}",
                    "type": "message",
                    "role": "assistant",
                    "model": body["model"],
                    "content": [],
                    "stop_reason": None,
                    "stop_sequence": None,
                    "usage": {"input_tokens": 20, "output_tokens": 1},
                },
            },
        )
        for index, block in enumerate(blocks):
            if isinstance(block, str):
                await send(
                    "content_block_start",
                    {"type": "content_block_start", "index": index, "content_block": {"type": "text", "text": ""}},
                )
                await send(
                    "content_block_delta",
                    {"type": "content_block_delta", "index": index, "delta": {"type": "text_delta", "text": block}},
                )
            else:
                await send(
                    "content_block_start",
                    {
                        "type": "content_block_start",
                        "index": index,
                        "content_block": {
                            "type": "tool_use",
                            "id": f"toolu_{uuid.uuid4().hex[:16]}",
                            "name": block.name,
                            "input": {},
                        },
                    },
                )
                await send(
                    "content_block_delta",
                    {
                        "type": "content_block_delta",
                        "index": index,
                        "delta": {"type": "input_json_delta", "partial_json": json.dumps(block.input)},
                    },
                )
            await send("content_block_stop", {"type": "content_block_stop", "index": index})
        stop_reason = "tool_use" if any(isinstance(block, ToolUse) for block in blocks) else "end_turn"
        await send(
            "message_delta",
            {
                "type": "message_delta",
                "delta": {"stop_reason": stop_reason, "stop_sequence": None},
                "usage": {"output_tokens": 8},
            },
        )
        await send("message_stop", {"type": "message_stop"})
        await response.write_eof()
        return response


@dataclass
class SeqHarness:
    tenant: str
    provider: ScriptedAnthropic
    conversation_id: str

    async def root_turn(self, prompt: str) -> None:
        result = await trigger_agent_follow_up(
            conversation_id=self.conversation_id,
            prompt=prompt,
            seed_part_id=f"seq_test_{uuid.uuid4().hex[:12]}",
            trigger_type="seq_ownership_test",
            trigger_display="Seq ownership test",
            call_id_prefix="seq_test",
            run_kwargs={"enable_reflection": False, "persist_trace_phases": True},
        )
        assert not result.failed, result.error

    async def parts(self) -> list[ConversationPartData]:
        return sorted(await ConversationService.get_conversation_parts(self.conversation_id), key=lambda p: p.seq)

    async def child_call_ids(self) -> list[str]:
        return [
            part.call_id
            for part in await self.parts()
            if part.part_type == "sub_agent_request" and part.call_id is not None
        ]

    def assert_clean(self, logs: pytest.LogCaptureFixture) -> None:
        """No scripted provider call failed and no writer hit or masked a seq collision."""
        assert self.provider.script_errors == []
        assert self.provider.concurrent_writes
        collisions = [
            record.getMessage()
            for record in logs.records
            if getattr(record, "event", None) == "conversation.seq_collision"
            or "recovered from duplicate conversation seq" in record.getMessage()
        ]
        assert collisions == []

    async def wait_for(self, predicate: Callable[[list[ConversationPartData]], bool], what: str) -> None:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + _SETTLE_TIMEOUT_SECONDS
        while not predicate(await self.parts()):
            assert self.provider.script_errors == []
            assert loop.time() < deadline, f"timed out waiting for {what}"
            await asyncio.sleep(0.25)


def _agent_texts(parts: list[ConversationPartData], scope_call_id: str) -> list[ConversationPartData]:
    return [
        part
        for part in parts
        if part.part_type == AGENT_TEXT_PART_TYPE and part.parent_call_id == scope_call_id and part.content
    ]


def _completed_children(parts: list[ConversationPartData], expected: int) -> bool:
    responses = [part for part in parts if part.part_type == "sub_agent_response" and part.status == "completed"]
    return len(responses) >= expected


def _assert_children_own_their_blocks(parts: list[ConversationPartData], child_call_ids: list[str]) -> None:
    """Each child's reserved block holds only rows written inside that child's own scope.

    The parent's ``sub_agent_request`` row for a child is the parent's write,
    so it must sit in the parent's block, never inside the child's.
    """
    for child_call_id in child_call_ids:
        scope = {child_call_id}
        for part in parts:
            if part.parent_call_id in scope and part.call_id is not None:
                scope.add(part.call_id)
        delegated_query = min(
            (part for part in parts if part.part_type == "user" and part.parent_call_id == child_call_id),
            key=lambda part: part.seq,
        )
        block = range(delegated_query.seq, delegated_query.seq + _BLOCK_SIZE)
        intruders = [
            (part.seq, part.part_type, part.parent_call_id, part.call_id)
            for part in parts
            if part.seq in block and part.parent_call_id not in scope
        ]
        assert intruders == [], f"rows written inside child {child_call_id}'s block: {intruders}"


def _tool_output(parts: list[ConversationPartData], tool_name: str) -> list[dict[str, Any]]:
    requests = {
        part.call_id: part for part in parts if part.part_type == "tool_request" and part.tool_name == tool_name
    }
    return [
        part.output_data
        for part in parts
        if part.part_type == "tool_response" and part.call_id in requests and isinstance(part.output_data, dict)
    ]


@pytest.fixture
def framework_logs(caplog: pytest.LogCaptureFixture) -> Iterator[pytest.LogCaptureFixture]:
    """Capture ``agent_framework`` records; that logger does not propagate to the root handler."""
    framework_logger = logging.getLogger("agent_framework")
    framework_logger.addHandler(caplog.handler)
    caplog.handler.setLevel(logging.WARNING)
    try:
        yield caplog
    finally:
        framework_logger.removeHandler(caplog.handler)


@pytest_asyncio.fixture
async def seq_harness(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Callable[[Any], Any]]:
    """Yield a factory that starts the scripted provider, the worker and a conversation."""
    tenant = f"processing-test-seqown-{uuid.uuid4().hex[:12]}"
    provisioner = TenantProvisioner()
    if not await provisioner.create_database(tenant):
        raise RuntimeError(f"Disposable tenant database already exists: {tenant}")
    runners: list[web.AppRunner] = []
    worker_tasks: list[asyncio.Task[None]] = []
    try:
        await provisioner.run_migrations(tenant)
        monkeypatch.setenv("TENANT", tenant)
        monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-seq-owner")
        monkeypatch.setenv("BATCH_WORKER_POLL_INTERVAL_SECONDS", "0.2")
        monkeypatch.setenv("INTERNAL_API_TOKEN", "seq-owner-internal")
        async with tenant_context(tenant):
            db = await get_database()
            bootstrap = await bootstrap_tenant(db)
            assert bootstrap.errors == []
            agents = {agent.name: agent for agent in await db.list_agents(limit=None)}
            for name in _SCRIPTED_AGENTS:
                await db.update_agent(agents[name].id, {"llm_config": {"model": _MODEL, "temperature": 0.0}})
            llm_service = get_tenant_llm_service()
            policy = await llm_service.get_model_policy(tenant)
            await llm_service.set_model_availability(
                tenant,
                disabled_providers=[],
                enabled_models=sorted(policy.enabled_models | {_MODEL}),
                updated_by="seq-ownership-test",
            )
            principal = set_full_context_fixture(
                None, tenant, "seq-owner", agent_id=agents["MainAgent"].id, is_tenant_admin=True
            )

            async def start(script: Callable[[ProviderCall], Any]) -> SeqHarness:
                provider = ScriptedAnthropic(script, tenant)
                app = web.Application()
                app.router.add_post("/v1/messages", provider.handle)
                runner = web.AppRunner(app)
                await runner.setup()
                runners.append(runner)
                site = web.TCPSite(runner, "127.0.0.1", 0)
                await site.start()
                port = site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]
                monkeypatch.setenv("ANTHROPIC_API_BASE", f"http://127.0.0.1:{port}")
                worker = BatchJobWorker(tenant=tenant)
                worker_tasks.append(asyncio.create_task(worker.run()))
                conversation = await ConversationService.create_conversation(
                    owner_user_id=principal.user_id,
                    title="Seq ownership",
                    agent_id=agents["MainAgent"].id,
                )
                provider.conversation_id = conversation.id
                return SeqHarness(tenant=tenant, provider=provider, conversation_id=conversation.id)

            yield start
            for task in worker_tasks:
                task.cancel()
            await asyncio.gather(*worker_tasks, return_exceptions=True)
            await drain_background_tasks()
    finally:
        for runner in runners:
            await runner.cleanup()
        entry = _tenant_database_registry.detach_for_testing(tenant)
        if entry is not None:
            await entry.close()
        result = await provisioner.deprovision_tenant(tenant, force=True, deprovision_s3_bucket=False)
        if not result.database_dropped:
            raise RuntimeError(f"Disposable tenant database was not dropped: {tenant}")


_COLORS = {"CHILD_1": "blue", "CHILD_2": "green", "CHILD_3": "red"}


def _ask_parent(marker: str) -> ToolUse:
    return ToolUse("ResearchAgent", {"message": f"{marker}: ask the parent which color to use", "blocking": False})


def _inline_reply_script(
    dispatch: Callable[[ProviderCall], list[str | ToolUse] | None],
) -> Callable[[ProviderCall], Any]:
    """Children ask the parent and block; the parent answers with send_and_wait.

    ``dispatch`` returns the root's dispatching tool calls for a request, or
    ``None`` when the root is not dispatching (wakes and completion follow-ups).
    """

    def script(call: ProviderCall) -> list[str | ToolUse]:
        results = call.last_tool_results()
        if call.is_child:
            if call.follows_own_reply:
                return ["finished"]
            # A child's scoped history may carry earlier same-named
            # invocations, so its own task is the last one named.
            task = call.last_user_text()
            positions = {marker: task.rfind(f"{marker}: ask the parent") for marker in _COLORS}
            child = max(positions, key=lambda marker: positions[marker])
            if positions[child] < 0:
                reply = json.loads(results["message_parent"])["reply"]
                return [f"done: {reply['content']}" if reply is not None else "no reply from the parent"]
            return [
                ToolUse(
                    "message_parent",
                    {"message": f"Which color for {child}?", "mode": "send_and_wait", "timeout_seconds": 90},
                )
            ]
        planned = dispatch(call)
        if planned is not None:
            return planned
        if results:
            return ["noted"]
        prompt = call.last_user_text()
        if "<sub_agent_message" in prompt:
            child = next(marker for marker in _COLORS if f"Which color for {marker}?" in prompt)
            task_id = _TASK_ID_RE.search(prompt)
            assert task_id is not None, prompt
            return [
                ToolUse(
                    "message_sub_agent",
                    {
                        "task_id": task_id.group(1),
                        "message": _COLORS[child],
                        "mode": "send_and_wait",
                        "timeout_seconds": 90,
                    },
                )
            ]
        return ["ack"]

    return script


def _assert_inline_replies(parts: list[ConversationPartData], child_call_ids: list[str]) -> None:
    replies = [
        output["reply"]["content"] if output["reply"] is not None else None
        for output in _tool_output(parts, "message_sub_agent")
    ]
    assert sorted(replies) == sorted(f"done: {_COLORS[marker]}" for marker in _COLORS)
    for child_call_id in child_call_ids:
        parent_reply = next(
            part
            for part in parts
            if part.part_type == "user"
            and part.parent_call_id == child_call_id
            and part.extra_metadata.get("message_kind") == "parent_agent_message"
        )
        texts = _agent_texts(parts, child_call_id)
        answer = next(part for part in texts if part.content == f"done: {parent_reply.content}")
        assert answer.seq > parent_reply.seq
        assert all(
            part.seq > parent_reply.seq
            for part in parts
            if part.parent_call_id == child_call_id
            and part.started_at is not None
            and parent_reply.started_at is not None
            and part.started_at > answer.started_at
        )


@pytest.mark.asyncio
async def test_parallel_children_receive_inline_replies_in_owned_blocks(seq_harness, framework_logs):
    """Three children dispatched in one batch each ask the parent and get an inline reply.

    Fails when the dispatching parent writes into a sibling's block, when the
    follow-up wake run writes past its reservation, or when a child writes its
    answer in its old block (the parent's send_and_wait never sees it).
    """

    def dispatch(call: ProviderCall) -> list[str | ToolUse] | None:
        if call.last_tool_results() or "START" not in call.last_user_text():
            return None
        return [_ask_parent(marker) for marker in _COLORS]

    harness = await seq_harness(_inline_reply_script(dispatch))
    await harness.root_turn("START")
    await harness.wait_for(lambda parts: _completed_children(parts, 3), "three completed children")
    await harness.wait_for(
        lambda parts: len(_tool_output(parts, "message_sub_agent")) == 3, "three answered parent messages"
    )
    await drain_background_tasks()

    parts = await harness.parts()
    child_call_ids = await harness.child_call_ids()
    assert len(child_call_ids) == 3
    _assert_inline_replies(parts, child_call_ids)
    _assert_children_own_their_blocks(parts, child_call_ids)
    harness.assert_clean(framework_logs)


@pytest.mark.asyncio
async def test_children_dispatched_in_separate_turns_keep_disjoint_blocks(seq_harness, framework_logs):
    """One root run dispatches a child per model turn; each is answered inline and no two share a block.

    Fails when the dispatching parent keeps writing from the end of a child's
    block, a range the next sibling's reservation is handed.
    """

    def dispatch(call: ProviderCall) -> list[str | ToolUse] | None:
        results = call.last_tool_results()
        if not results and "START" in call.last_user_text():
            return [_ask_parent("CHILD_1")]
        if set(results) != {"ResearchAgent"}:
            return None
        dispatched = sum(
            1
            for message in call.messages
            if message["role"] == "assistant" and isinstance(message["content"], list)
            for block in message["content"]
            if block.get("type") == "tool_use" and block["name"] == "ResearchAgent"
        )
        markers = list(_COLORS)
        return [_ask_parent(markers[dispatched])] if dispatched < len(markers) else None

    harness = await seq_harness(_inline_reply_script(dispatch))
    await harness.root_turn("START")
    await harness.wait_for(lambda parts: _completed_children(parts, 3), "three completed children")
    await harness.wait_for(
        lambda parts: len(_tool_output(parts, "message_sub_agent")) == 3, "three answered parent messages"
    )
    await drain_background_tasks()

    parts = await harness.parts()
    child_call_ids = await harness.child_call_ids()
    assert len(child_call_ids) == 3
    _assert_inline_replies(parts, child_call_ids)
    _assert_children_own_their_blocks(parts, child_call_ids)
    harness.assert_clean(framework_logs)


@pytest.mark.asyncio
async def test_turn_boundary_reply_orders_after_the_injected_parent_message(seq_harness, framework_logs):
    """A parent message sent with mode='send' is injected at the child's turn boundary.

    The child's answer must sort after that injected row; it fails when the
    child keeps writing from its dispatch block.
    """
    parent_message_sent = asyncio.Event()

    async def script(call: ProviderCall) -> list[str | ToolUse]:
        results = call.last_tool_results()
        if call.is_child:
            if call.follows_own_reply:
                return ["finished"]
            if "use red" in call.last_user_text():
                return ["done: red"]
            if "message_parent" in results:
                # Hold the child's next model call until the parent's message
                # is persisted, so the following turn boundary injects it.
                await asyncio.wait_for(parent_message_sent.wait(), _SETTLE_TIMEOUT_SECONDS)
                return [ToolUse("get_current_conversation_link", {"label": "seq test"})]
            if "get_current_conversation_link" in results:
                return ["no guidance arrived"]
            return [ToolUse("message_parent", {"message": "Starting the task.", "mode": "send_and_continue"})]
        if "message_sub_agent" in results:
            parent_message_sent.set()
            return ["sent"]
        if results:
            return ["noted"]
        prompt = call.last_user_text()
        if "<sub_agent_message" in prompt:
            task_id = _TASK_ID_RE.search(prompt)
            assert task_id is not None, prompt
            return [ToolUse("message_sub_agent", {"task_id": task_id.group(1), "message": "use red", "mode": "send"})]
        if "START" in prompt:
            return [ToolUse("ResearchAgent", {"message": "CHILD_B: start, then follow guidance", "blocking": False})]
        return ["ack"]

    harness = await seq_harness(script)
    await harness.root_turn("START")
    await harness.wait_for(lambda parts: _completed_children(parts, 1), "the completed child")
    await drain_background_tasks()

    parts = await harness.parts()
    (child_call_id,) = await harness.child_call_ids()
    injected = next(
        part
        for part in parts
        if part.part_type == "user" and part.parent_call_id == child_call_id and part.content == "use red"
    )
    answer = next(part for part in _agent_texts(parts, child_call_id) if part.content == "done: red")
    assert answer.seq > injected.seq
    scope = [part for part in parts if part.parent_call_id == child_call_id]
    assert scope.index(injected) < scope.index(answer)
    _assert_children_own_their_blocks(parts, [child_call_id])
    harness.assert_clean(framework_logs)


@pytest.mark.asyncio
async def test_a_duplicate_part_seq_fails_loudly(seq_harness, framework_logs):
    """A writer that reuses a taken seq gets the integrity error and a collision event, never a new seq."""
    harness = await seq_harness(lambda _call: ["unused"])
    seq = await ConversationService.reserve_conversation_part_seq_block(harness.conversation_id, block_size=1)
    await ExecutionService.record_agent_text_segment(
        conversation_id=harness.conversation_id,
        call_id="root_call",
        parent_call_id=None,
        root_call_id="root_call",
        content="first writer",
        seq=seq,
    )

    with pytest.raises(IntegrityError):
        await ExecutionService.record_agent_text_segment(
            conversation_id=harness.conversation_id,
            call_id="root_call",
            parent_call_id=None,
            root_call_id="root_call",
            content="second writer",
            seq=seq,
        )

    parts = await harness.parts()
    assert [part.content for part in parts] == ["first writer"]
    assert [getattr(record, "event", None) for record in framework_logs.records].count(
        "conversation.seq_collision"
    ) == 1
