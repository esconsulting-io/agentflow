"""Real background sub-agent children for integration tests.

A disposable, migrated and bootstrapped tenant; the root agent and its
sub-agents run their production turn loops; background children run on an
in-process ``BatchJobWorker``; child-to-parent wakes and completion follow-ups
run through the outbox. The only stand-in is the model provider, served over
HTTP by a scripted Anthropic Messages endpoint (``ScriptedAnthropic``), so
every request the agents make is recorded and every reply is replayed at the
transport layer.

Tools are exercised through the production ``Tool.run`` with a real
``ToolRuntimeContext`` (``BackgroundChildren.run_tool``).
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from contextlib import AsyncExitStack, asynccontextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
import json
import logging
import os
import re
from typing import Any
import uuid

from aiohttp import web
import httpx
import pytest
import sqlalchemy as sa

from agentflow_core.agent_catalog import shared_registry
from agentflow_core.agents.response_write_fences import bind_response_root, standalone_conversation_writer
from agentflow_core.agents.root_agent_follow_up_service import trigger_agent_follow_up
from agentflow_core.batch.job_store import create_job, get_results, get_status, is_terminal_async_job_status
from agentflow_core.bootstrap.database_registry import DatabaseBackedRegistry
from agentflow_core.budget import funder_runtime
from agentflow_core.budget.funder_authority import FunderRedisAuthority
from agentflow_core.catalog_authoring.agent_catalog_store import AgentCatalogStore
from agentflow_core.chat_runs.agent_chat_runtime import settle_conversation_run
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.database.base import ConversationPartData
from agentflow_core.database.connection import _tenant_database_registry, get_database, tenant_context
from agentflow_core.database.errors import DatabaseBusyError
from agentflow_core.database.job_control.job_identity import sub_agent_async_job_id
from agentflow_core.database.tenant_provisioning import TenantProvisioner
from agentflow_core.execution.runtime_context import AgentInvocationMode, RuntimeContext
from agentflow_core.job_admission import JobMetadata
from agentflow_core.models.executable import EventType
from agentflow_core.security.redaction import redact_value
from agentflow_core.tenant_models.tenant_llm_service import get_tenant_llm_service
from agentflow_core.tools.registry import tool_registry
from agentflow_core.tools.runtime_context import ToolRuntimeContext, build_tool_runtime_context
from agentflow_core.utils.async_tasks import drain_background_tasks
from agentflow_core.workers.batch_worker import BatchJobWorker, batch_worker_poll_interval_seconds
from tests.fixtures.internal_proxy import configure_test_internal_proxy
from tests.fixtures.principals import set_full_context_fixture
from tests.fixtures.process_settings import configure_process_settings

MODEL = "anthropic/claude-haiku-4-5-20251001"
SCRIPTED_AGENTS = ("MainAgent", "ResearchAgent", "DefaultSubAgent")
SETTLE_TIMEOUT_SECONDS = 120.0
_POLL_SECONDS = 0.1
# The statement list of the active ``count_statements`` block; SQLAlchemy runs cursor events in a greenlet that
# carries the awaiting task's context, so the listener sees which block (if any) issued a statement.
_STATEMENT_SINK: ContextVar[list[str] | None] = ContextVar("orchestration_test_statement_sink", default=None)
TASK_ID_RE = re.compile(r'task_id="([^"]+)"')
USER_SUBJECT = "orchestration-owner"


@dataclass(frozen=True)
class ToolUse:
    name: str
    input: dict[str, Any]


@dataclass(frozen=True)
class ProviderError:
    """A non-retryable provider failure the scripted endpoint returns instead of a reply."""

    message: str
    status: int = 400


@dataclass(frozen=True)
class ProviderCall:
    """One Messages API request, reduced to what a script decides on."""

    tool_names: frozenset[str]
    messages: list[dict[str, Any]]
    system: str
    tool_choice: Any = None

    @property
    def agent(self) -> str:
        """Which bootstrapped agent made the request, from its role prompt block."""
        if "<research_role>" in self.system:
            return "ResearchAgent"
        if "<default_sub_agent_role>" in self.system:
            return "DefaultSubAgent"
        return "MainAgent"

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
        return block_text(last["content"]) if last["role"] == "user" else ""

    def all_text(self) -> str:
        return "\n".join(block_text(message["content"]) for message in self.messages)

    def last_tool_results(self) -> dict[str, str]:
        """Tool name -> result text for the tool results in the final user message."""
        last = self.messages[-1]
        content = last.get("content")
        if last["role"] != "user" or not isinstance(content, list):
            return {}
        names = self._tool_names_by_id()
        return {
            names[block["tool_use_id"]]: block_text(block.get("content"))
            for block in content
            if block.get("type") == "tool_result"
        }


def block_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    parts: list[str] = []
    for block in content:
        if block.get("type") == "text":
            parts.append(block["text"])
        elif block.get("type") == "tool_result":
            parts.append(block_text(block.get("content")))
    return "\n".join(parts)


def _system_text(body: dict[str, Any]) -> str:
    system = body.get("system")
    if isinstance(system, str):
        return system
    if isinstance(system, list):
        return "\n".join(block.get("text", "") for block in system if isinstance(block, dict))
    return ""


Script = Callable[[ProviderCall], Any]


@dataclass
class ScriptedAnthropic:
    """A local Anthropic Messages endpoint whose replies come from a test script."""

    script: Script
    calls: list[ProviderCall] = field(default_factory=list)
    script_errors: list[str] = field(default_factory=list)
    before_reply: Callable[[ProviderCall], Any] | None = None
    # Awaited after the first content delta is on the wire, so a test can act while a response is mid-stream.
    mid_stream: Callable[[ProviderCall], Any] | None = None

    async def handle(self, request: web.Request) -> web.StreamResponse:
        body = await request.json()
        call = ProviderCall(
            tool_names=frozenset(tool["name"] for tool in body.get("tools", [])),
            messages=body["messages"],
            system=_system_text(body),
            tool_choice=body.get("tool_choice"),
        )
        self.calls.append(call)
        try:
            if self.before_reply is not None:
                hook = self.before_reply(call)
                if asyncio.iscoroutine(hook):
                    await hook
            reply = self.script(call)
            blocks = await reply if asyncio.iscoroutine(reply) else reply
        except Exception as exc:  # noqa: BLE001 - surfaced by BackgroundChildren.assert_clean, not as an opaque 500
            self.script_errors.append(f"{type(exc).__name__}: {exc}")
            raise
        if isinstance(blocks, ProviderError):
            return web.json_response(
                {"type": "error", "error": {"type": "invalid_request_error", "message": blocks.message}},
                status=blocks.status,
            )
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
            if index == 0 and self.mid_stream is not None:
                hook = self.mid_stream(call)
                if asyncio.iscoroutine(hook):
                    await hook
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


@dataclass(frozen=True)
class ToolOutcome:
    """What ``Tool.run`` produced: exactly one of a result or a structured error."""

    result: Any
    error: dict[str, Any] | None

    def ok(self) -> Any:
        assert self.error is None, self.error
        return self.result

    def failed(self, error_type: str) -> dict[str, Any]:
        assert self.error is not None, f"expected {error_type}, got result {self.result!r}"
        assert self.error["error_type"] == error_type, self.error
        assert self.error["retryable"] is False, self.error
        return self.error


@asynccontextmanager
async def count_database_statements() -> AsyncIterator[list[str]]:
    """Count this task's SQL, excluding independent workers on the same tenant engine."""
    statements: list[str] = []
    db = await get_database()
    engine = db.engine
    assert engine is not None

    def record(_conn: Any, _cursor: Any, statement: str, *_args: Any) -> None:
        if _STATEMENT_SINK.get() is statements:
            statements.append(statement)

    token = _STATEMENT_SINK.set(statements)
    sa.event.listen(engine.sync_engine, "before_cursor_execute", record)
    try:
        yield statements
    finally:
        sa.event.remove(engine.sync_engine, "before_cursor_execute", record)
        _STATEMENT_SINK.reset(token)


@dataclass
class BackgroundChildren:
    tenant: str
    provider: ScriptedAnthropic
    conversation_id: str
    agent_ids: dict[str, str]
    user_id: str
    worker: BatchJobWorker

    @asynccontextmanager
    async def parent_turn(self) -> AsyncIterator[ToolRuntimeContext]:
        """Admit an actual new parent turn for positive tool writes, never for reader/denial probes."""
        root_id = f"orch_parent_{uuid.uuid4().hex[:12]}"
        async with standalone_conversation_writer(
            conversation_id=self.conversation_id,
            call_id=root_id,
            parent_call_id=None,
            user_id=self.user_id,
            message_id=None,
            agent_id=self.agent_ids["MainAgent"],
        ) as run:
            assert run is not None and run.root_call_id == root_id
            with bind_response_root(run.root_call_id):
                runtime = self.runtime()
                runtime = replace(
                    runtime,
                    execution=replace(
                        runtime.execution, parent_call_id=run.root_call_id, root_call_id=run.root_call_id
                    ),
                )
                try:
                    yield runtime
                finally:
                    await drain_background_tasks()
                assert await settle_conversation_run(run_id=run.id, status="completed") is None

    async def root_turn(self, prompt: str, *, selected_tools: list[str] | None = None) -> None:
        result = await trigger_agent_follow_up(
            conversation_id=self.conversation_id,
            prompt=prompt,
            seed_part_id=f"orch_test_{uuid.uuid4().hex[:12]}",
            trigger_type="orchestration_test",
            trigger_display="Orchestration test",
            call_id_prefix="orch_test",
            run_kwargs={"selected_tools": selected_tools},
        )
        assert not result.failed, result.error

    async def new_conversation(self) -> str:
        """Another conversation of the same user and root agent."""
        conversation = await ConversationService.create_conversation(
            owner_user_id=self.user_id, title="Other", agent_id=self.agent_ids["MainAgent"]
        )
        return conversation.id

    async def parts(self) -> list[ConversationPartData]:
        return sorted(await ConversationService.get_conversation_parts(self.conversation_id), key=lambda p: p.seq)

    async def part_rows(self) -> list[ConversationPartData]:
        """``parts()`` without the compressed trace payloads, for reads that repeat."""
        rows = await ConversationService.get_conversation_parts(self.conversation_id, hydrate_trace_payloads=False)
        return sorted(rows, key=lambda p: p.seq)

    async def child_call_ids(self) -> list[str]:
        return [
            part.call_id
            for part in await self.part_rows()
            if part.part_type == "sub_agent_request" and part.call_id is not None
        ]

    async def background_task_id(self, tool_name: str, message: str) -> str:
        """Task id of the background dispatch of ``tool_name`` with ``message``.

        Sibling dispatches from one model turn reserve their seq blocks concurrently, so their seq order is
        not their order in the turn; tell them apart by what they were asked.
        """
        (task_id,) = [
            sub_agent_async_job_id(self.conversation_id, part.call_id)
            for part in await self.part_rows()
            if part.part_type == "sub_agent_request"
            and part.tool_name == tool_name
            and part.call_id is not None
            and part.input_data is not None
            and part.input_data.get("message") == message
        ]
        return task_id

    async def background_task_ids(self, tool_name: str) -> list[str]:
        """Task ids of the background (non-blocking) dispatches of ``tool_name``, in seq order."""
        task_ids: list[str] = []
        for part in await self.part_rows():
            if part.part_type != "sub_agent_request" or part.tool_name != tool_name or part.call_id is None:
                continue
            task_id = sub_agent_async_job_id(self.conversation_id, part.call_id)
            if await get_status(task_id) is not None:
                task_ids.append(task_id)
        return task_ids

    async def job(self, task_id: str) -> dict[str, Any]:
        job = await get_status(task_id)
        assert job is not None, task_id
        return job

    async def call_id_of(self, task_id: str) -> str:
        """The provider tool-call id of a background dispatch; job ids are conversation-scoped digests of it."""
        return (await self.job(task_id))["metadata"]["config"]["tool_call_id"]

    async def wait_for(self, predicate: Callable[[list[ConversationPartData]], bool], what: str) -> None:
        """Poll the conversation's part rows until ``predicate`` holds.

        The rows come without their compressed trace payloads: decoding every payload on every poll costs more
        than the turns being waited for. A test that asserts on payloads reads ``parts()`` once afterwards.
        """
        loop = asyncio.get_running_loop()
        deadline = loop.time() + SETTLE_TIMEOUT_SECONDS
        while not predicate(await self.part_rows()):
            assert self.provider.script_errors == []
            assert loop.time() < deadline, f"timed out waiting for {what}"
            await asyncio.sleep(_POLL_SECONDS)

    async def wait_for_status(self, task_id: str, statuses: set[str]) -> dict[str, Any]:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + SETTLE_TIMEOUT_SECONDS
        # A follow-up job is enqueued after its trigger finishes, so the row may not exist yet.
        while (job := await get_status(task_id)) is None or job["status"] not in statuses:
            if job is not None and is_terminal_async_job_status(job["status"]):
                items = await get_results(task_id, limit=1)
                evidence = {
                    "task_id": task_id,
                    "status": job["status"],
                    "error": job.get("error"),
                    "script_errors": self.provider.script_errors,
                    "items": [{key: item[key] for key in ("index", "status", "result", "error")} for item in items],
                }
                raise AssertionError(f"Expected {statuses}, got terminal job: {redact_value(evidence, max_depth=7)}")
            assert self.provider.script_errors == [], redact_value(self.provider.script_errors)
            assert loop.time() < deadline, f"timed out waiting for {task_id} to reach {statuses}"
            await asyncio.sleep(_POLL_SECONDS)
        return job

    async def wait_for_background_idle(self) -> None:
        """Wait until no background work is left that could still write to the conversation.

        A finished child reaches its parent through an outbox row, then a follow-up job, then a worker task. Each
        step commits the next one before it ends, so no running task followed by no outbox row and no claimable job
        means nothing more can arrive. A run that outlives its cancelled row still holds its worker task. Outbox rows
        parked after a failed attempt have no sweeper here, and jobs deferred by ``queue_deferred_child`` are not
        due, so neither counts.
        """
        loop = asyncio.get_running_loop()
        deadline = loop.time() + SETTLE_TIMEOUT_SECONDS
        while True:
            running = [job_id for job_id, task in self.worker._async_job_tasks.items() if not task.done()]
            pending = (
                await self.execute(
                    """
                    SELECT (SELECT count(*) FROM persistence_outbox WHERE attempts = 0) AS outbox_rows,
                           (SELECT count(*) FROM batch_jobs
                            WHERE status IN ('queued', 'processing')
                              AND (run_after IS NULL OR run_after <= now())) AS jobs
                    """
                )
            ).one()
            if not running and pending == (0, 0):
                return
            assert self.provider.script_errors == []
            assert loop.time() < deadline, f"background work never settled: tasks {running}, rows {pending}"
            await asyncio.sleep(_POLL_SECONDS)

    async def wait_for_parent_wake(self) -> None:
        """Wait until the root agent's turn for a child-to-parent wake has made its provider call."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + SETTLE_TIMEOUT_SECONDS
        while not any(
            call.agent == "MainAgent" and "<sub_agent_message" in call.last_user_text() for call in self.provider.calls
        ):
            assert self.provider.script_errors == []
            assert loop.time() < deadline, "the parent wake never ran"
            await asyncio.sleep(_POLL_SECONDS)

    def runtime(
        self,
        *,
        agent: str = "MainAgent",
        user_id: str | None | type[Ellipsis] = ...,
        conversation_id: str | None | type[Ellipsis] = ...,
        parent_call_id: str | None = None,
        background_task_id: str | None = None,
        skills: list[str] | None = None,
        artifacts: list[str] | None = None,
        goal_mode_active: bool = False,
    ) -> ToolRuntimeContext:
        """A real tool runtime for ``agent`` in this conversation (or as overridden).

        ``skills`` / ``artifacts`` narrow the run's resource scope, as a request's selection does.
        """
        request_context = RuntimeContext(
            memory_enabled=True,
            agent_invocation_mode=AgentInvocationMode.DELEGATED if parent_call_id else AgentInvocationMode.DIRECT,
            interactive_client=background_task_id is None,
            background_task_id=background_task_id,
            skills=skills,
            artifacts=artifacts,
            goal_mode_active=goal_mode_active,
        )
        # Direct tool calls still run inside a root invocation, just as the agent's tool loop does.
        invocation_id = "orch_test_root" if parent_call_id is None else parent_call_id
        return build_tool_runtime_context(
            call_id=f"call_test_{uuid.uuid4().hex[:12]}",
            parent_call_id=invocation_id,
            root_call_id=invocation_id,
            conversation_id=self.conversation_id if conversation_id is ... else conversation_id,  # type: ignore[arg-type]
            agent_id=self.agent_ids[agent],
            tenant_id=self.tenant,
            user_id=self.user_id if user_id is ... else user_id,  # type: ignore[arg-type]
            request_context=request_context,
        )

    def child_runtime(self, child_call_id: str, *, agent: str = "ResearchAgent") -> ToolRuntimeContext:
        """The runtime a background child's own tool call gets (``message_parent``)."""
        return self.runtime(
            agent=agent,
            parent_call_id=child_call_id,
            background_task_id=sub_agent_async_job_id(self.conversation_id, child_call_id),
        )

    async def run_tool(self, tool_name: str, arguments: dict[str, Any], runtime: ToolRuntimeContext) -> ToolOutcome:
        """Run ``tool_name`` through the production ``Tool.run`` and return its result or error."""
        tool = tool_registry.get_tool(tool_name)
        assert tool is not None, tool_name
        async with tenant_context(self.tenant):
            events = [event async for event in tool.run(arguments, runtime=runtime)]
        errors = [event.content for event in events if event.type == EventType.ERROR]
        if errors:
            assert len(errors) == 1, errors
            return ToolOutcome(result=None, error=errors[0])
        ends = [event for event in events if event.type == EventType.END]
        assert len(ends) == 1, [event.type for event in events]
        content = ends[0].content
        return ToolOutcome(result=content["result"] if isinstance(content, dict) else content, error=None)

    def assert_clean(self) -> None:
        assert self.provider.script_errors == []

    async def queue_deferred_child(self, tool_name: str = "ResearchAgent") -> str:
        """A sub-agent job the root agent dispatched in this conversation that the worker will not claim yet.

        It is written through the production job store exactly as a background
        dispatch writes it, with ``run_after`` an hour out, so it stays queued.
        """
        tool_call_id = f"toolu_deferred_{uuid.uuid4().hex[:12]}"
        task_id = sub_agent_async_job_id(self.conversation_id, tool_call_id)
        existing = await create_job(
            job_id=task_id,
            user_id=self.user_id,
            items=[{"tool_call_id": tool_call_id, "tool_name": tool_name, "input": {"message": "deferred"}}],
            metadata=JobMetadata(
                operation="sub_agent_async",
                config={
                    "operation": "sub_agent_async",
                    "mode": "non_blocking",
                    "agent_id": self.agent_ids["MainAgent"],
                    "conversation_id": self.conversation_id,
                    "tool_call_id": tool_call_id,
                    "tool_name": tool_name,
                    "parent_call_id": "orch_test_root",
                    "root_call_id": "orch_test_root",
                    "request_context": RuntimeContext(memory_enabled=True, background_task_id=task_id).to_payload(),
                },
            ),
            run_after=datetime.now(timezone.utc) + timedelta(hours=1),
        )
        assert existing is None
        return task_id

    @asynccontextmanager
    async def count_statements(self) -> AsyncIterator[list[str]]:
        async with count_database_statements() as statements:
            yield statements

    async def execute(self, sql: str, params: dict[str, Any] | None = None) -> Any:
        """Run one statement against the disposable tenant database."""
        db = await get_database()
        async with db.async_session_factory() as session:
            result = await session.execute(sa.text(sql), params or {})
            await session.commit()
            return result


@asynccontextmanager
async def background_children(monkeypatch: pytest.MonkeyPatch, prepared_catalog) -> AsyncIterator[Callable[..., Any]]:
    """Yield ``start(script)``, which starts the scripted provider, the worker and a conversation.

    The tenant is a copy from the ``prepared_catalog`` fixture.
    Everything is torn down and the tenant database is dropped on exit.
    """
    tenant = f"processing-test-orch-{uuid.uuid4().hex[:12]}"
    provisioner = TenantProvisioner()
    await prepared_catalog("OPENAI_API_KEY", "ANTHROPIC_API_KEY")(tenant)
    runners: list[web.AppRunner] = []
    worker_tasks: list[asyncio.Task[None]] = []
    workers: list[BatchJobWorker] = []
    # Every provider attempt is admitted through the process-owned Redis pool; the
    # root conftest keeps ordinary tests off REDIS_URL, so bind the real admission
    # authority the way ``funded_processing_tenant`` does.
    admission_url = os.environ.get("PROVIDER_ACCOUNTING_TEST_REDIS_URL", "redis://127.0.0.1:6379/15")
    try:
        with monkeypatch.context() as fixture_patch:
            async with FunderRedisAuthority.connect(admission_url) as admission_authority:
                fixture_patch.setattr(funder_runtime.funder_runtime, "authority", admission_authority)
                async with _background_children_tenant(fixture_patch, tenant, runners, worker_tasks, workers) as start:
                    yield start
    finally:
        entry = _tenant_database_registry.detach_for_testing(tenant)
        if entry is not None:
            await entry.close()
        result = await provisioner.deprovision_tenant(tenant, force=True, deprovision_s3_bucket=False)
        if not result.database_dropped:
            raise RuntimeError(f"Disposable tenant database was not dropped: {tenant}")


@asynccontextmanager
async def _background_children_tenant(
    monkeypatch: pytest.MonkeyPatch,
    tenant: str,
    runners: list[web.AppRunner],
    worker_tasks: list[asyncio.Task[None]],
    workers: list[BatchJobWorker],
) -> AsyncIterator[Callable[..., Any]]:
    try:
        monkeypatch.setenv("TENANT", tenant)
        monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-orch-review")
        configure_process_settings(monkeypatch, BATCH_WORKER_POLL_INTERVAL_SECONDS="0.2")
        configure_test_internal_proxy(monkeypatch)
        async with tenant_context(tenant):
            db = await get_database()
            registry = DatabaseBackedRegistry()
            monkeypatch.setattr(shared_registry.agent_registry_slot, "value", registry)
            await registry.ensure_tenant_ready()
            agents = {agent.name: agent for agent in await AgentCatalogStore(db).list_agents(limit=None)}
            for name in SCRIPTED_AGENTS:
                await AgentCatalogStore(db).update_agent(
                    agents[name].id, {"llm_config": {"model": MODEL, "temperature": 0.0}}
                )
            llm_service = get_tenant_llm_service()
            policy = await llm_service.get_model_policy(tenant)
            await llm_service.set_model_availability(
                tenant,
                disabled_providers=[],
                enabled_models=sorted(policy.enabled_models | {MODEL}),
                updated_by="orchestration-test",
            )
            principal = set_full_context_fixture(
                None, tenant, USER_SUBJECT, agent_id=agents["MainAgent"].id, is_tenant_admin=True
            )

            async def start(script: Script) -> BackgroundChildren:
                provider = ScriptedAnthropic(script)
                send = httpx.AsyncHTTPTransport.handle_async_request

                async def local_request(transport: httpx.AsyncHTTPTransport, request: httpx.Request) -> httpx.Response:
                    if request.url.host not in {"127.0.0.1", "localhost", "::1"}:
                        authority = f"{request.url.scheme}://{request.url.host}:{request.url.port}"
                        error = f"Scripted provider attempted external HTTP: {authority}"
                        provider.script_errors.append(error)
                        raise AssertionError(error)
                    return await send(transport, request)

                monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", local_request)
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
                workers.append(worker)

                async def poll_worker() -> None:
                    while True:
                        # The application supervisor retries on the next poll after admission pressure.
                        with suppress(DatabaseBusyError):
                            await worker.poll()
                        await asyncio.sleep(batch_worker_poll_interval_seconds())

                worker_tasks.append(asyncio.create_task(poll_worker()))
                conversation = await ConversationService.create_conversation(
                    owner_user_id=principal.user_id,
                    title="Orchestration",
                    agent_id=agents["MainAgent"].id,
                )
                return BackgroundChildren(
                    tenant=tenant,
                    provider=provider,
                    conversation_id=conversation.id,
                    agent_ids={name: agent.id for name, agent in agents.items()},
                    user_id=principal.user_id,
                    worker=worker,
                )

            try:
                yield start
            finally:
                for task in worker_tasks:
                    task.cancel()
                await asyncio.gather(*worker_tasks, return_exceptions=True)
                async with AsyncExitStack() as cleanup:
                    cleanup.push_async_callback(drain_background_tasks)
                    for worker in workers:
                        cleanup.push_async_callback(worker.shutdown_background_tasks)
                for task in worker_tasks:
                    if not task.cancelled():
                        task.result()
    finally:
        for runner in runners:
            await runner.cleanup()


def framework_log_capture(caplog: pytest.LogCaptureFixture) -> logging.Logger:
    """Route ``agent_framework`` records into ``caplog``; that logger does not propagate to the root handler."""
    framework_logger = logging.getLogger("agent_framework")
    framework_logger.addHandler(caplog.handler)
    caplog.handler.setLevel(logging.INFO)
    return framework_logger
