"""Whether a run can answer prompts in-turn, resolved through each real entry point.

``ask_question`` and the approval gate are the two places a run can wait on a
person. Each entry point binds its principal and builds its ``RuntimeContext``
the way production does, then drives the production tool through ``Tool.run``
against a disposable tenant database and real Redis:

* **chat / Slack** resolve the human caller as interactive, so a question pauses
  until it is answered.
* **async jobs** run under the ``internal_proxy`` principal, and **scheduled
  handlers** under the tenant service principal. Both are non-interactive, so a
  question returns ``needs_user_response`` at once.
* **a run with no principal and no flag** has no known client. It is
  non-interactive too: it must not wait 300 s for a person who is not there.

Approval-gated tools pause for a decision on every path: an approval is an inbox
item that any approver can resolve, not an in-turn prompt.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
import json
import time
from typing import Any
import uuid

import pytest

from framework.batch.job_store import (
    TOOL_ASYNC_JOB_ID_PREFIX,
    JobMetadata,
    async_job_id,
    create_job,
    get_results,
    get_status,
)
from framework.batch.processor import process_tool_job
from framework.context.tool_context import (
    build_internal_proxy_principal,
    clear_context,
    get_auth_principal,
    is_interactive_client,
    resolve_interactive_client,
    service_principal_context,
    set_full_context,
    set_tenant_context,
)
from framework.execution.runtime_context import AgentInvocationMode, RuntimeContext
from framework.models.approval_models import ApprovalStatus
from framework.models.executable import Event, EventType
from framework.services.agent_chat_runtime import settle_conversation_run
from framework.services.approval_manager import get_approval_manager
from framework.services.conversation_service import ConversationService
from framework.services.execution_service import ExecutionService
from framework.services.question_manager import get_question_manager
from framework.services.response_write_fences import bind_response_root, standalone_conversation_writer
from framework.tools.runtime_context import (
    ToolRuntimeContext,
    ToolRuntimeSnapshot,
    build_tool_runtime_context,
)
from framework.utils.async_tasks import drain_background_tasks
from tests.fixtures.principals import canonical_test_user_id, set_full_context_fixture
from tools.internal.ask_question import ask_question
from tools.settings.edit_settings import edit_settings

pytestmark = [
    pytest.mark.integration,
    pytest.mark.database,
    pytest.mark.asyncio,
    pytest.mark.usefixtures("processing_tenant"),
]

_USER_ID = canonical_test_user_id("interactivity-tester")
# A non-interactive question must come back on the request path, not after the
# 300 s production wait. The bound leaves room for a loaded CI host.
_NON_INTERACTIVE_BOUND_SECONDS = 2.0
_QUESTION = {"id": "details", "prompt": "Which quarter should I use?", "allow_freeform": True}

INTERACTIVE_ENTRY_POINTS = ("chat", "slack")


@pytest.fixture(autouse=True)
def _clean_context() -> Iterator[None]:
    clear_context()
    try:
        yield
    finally:
        clear_context()


def _chat_request_context(*, origin_type: str | None) -> RuntimeContext:
    """The run context chat preparation builds for the bound principal."""
    principal = get_auth_principal()
    assert principal is not None
    return RuntimeContext(
        agent_invocation_mode=AgentInvocationMode.DIRECT,
        interactive_client=resolve_interactive_client(
            principal_type=principal.principal_type,
            automated=False,
            origin_type=origin_type,
        ),
        origin_type=origin_type,
    )


@dataclass(frozen=True)
class _BoundEntryPoint:
    runtime: Callable[[], ToolRuntimeContext]
    job_snapshot: ToolRuntimeSnapshot | None = None


@contextmanager
def _entry_point(name: str, tenant_id: str, *, call_id: str) -> Iterator[_BoundEntryPoint]:
    """Bind the principal an entry point runs under and return its tool-runtime builder."""
    if name in ("chat", "slack"):
        set_full_context_fixture(bearer_token=None, tenant_id=tenant_id, user_id=_USER_ID)
        request_context = _chat_request_context(origin_type="slack" if name == "slack" else None)
        yield _BoundEntryPoint(lambda: build_tool_runtime_context(call_id=call_id, request_context=request_context))
    elif name == "async_job":
        # The parent chat turn serialized its runtime into the job; the worker
        # re-projects it under the internal-proxy principal it binds.
        set_full_context_fixture(bearer_token=None, tenant_id=tenant_id, user_id=_USER_ID)
        tool_runtime_payload = ToolRuntimeSnapshot.from_request_context(
            _chat_request_context(origin_type=None)
        ).to_payload()
        assert tool_runtime_payload["interactive_client"] is True
        set_full_context(
            bearer_token=None,
            tenant_id=tenant_id,
            user_id=_USER_ID,
            auth_principal=build_internal_proxy_principal(tenant_id=tenant_id, user_id=_USER_ID),
        )
        snapshot = ToolRuntimeSnapshot.from_payload(tool_runtime_payload)
        yield _BoundEntryPoint(
            lambda: build_tool_runtime_context(call_id=call_id, request_context=snapshot.to_request_context()),
            job_snapshot=snapshot,
        )
    elif name == "scheduled_handler":
        with service_principal_context(tenant_id):
            yield _BoundEntryPoint(lambda: build_tool_runtime_context(call_id=call_id))
    elif name == "unbound":
        set_tenant_context(tenant_id)
        yield _BoundEntryPoint(lambda: build_tool_runtime_context(call_id=call_id))
    else:
        raise AssertionError(f"unknown entry point {name!r}")


async def _drive(
    tool_name: str,
    stream: AsyncIterator[Any],
    *,
    on_event: Callable[[Event], Any] | None = None,
) -> list[Any]:
    events: list[Any] = []
    async for event in stream:
        events.append(event)
        if on_event is not None and isinstance(event, Event):
            await on_event(event)
    assert events, f"{tool_name} produced no events"
    return events


def _result(events: list[Any]) -> dict[str, Any]:
    return next(
        event.content
        for event in events
        if isinstance(event, Event)
        and event.type == EventType.DELTA
        and isinstance(event.content, dict)
        and "status" in event.content
    )


def _result_after(events: list[Any], marker: EventType) -> dict[str, Any]:
    typed = [event for event in events if isinstance(event, Event)]
    start = next(index for index, event in enumerate(typed) if event.type == marker)
    return next(
        event.content for event in typed[start:] if event.type == EventType.DELTA and isinstance(event.content, dict)
    )


def _types(events: list[Any]) -> list[EventType]:
    return [event.type for event in events if isinstance(event, Event)]


async def _question_is_pending(request_id: str) -> bool:
    """A non-interactive question registers no waiter, so nothing can answer it."""
    return await get_question_manager().respond_to_question(
        request_id=request_id,
        responder=_USER_ID,
        answers={"details": "late"},
    )


def _run_question(runtime: ToolRuntimeContext) -> AsyncIterator[Any]:
    return ask_question.get().run(
        input=json.dumps({"questions": [_QUESTION]}),
        call_id=runtime.execution.call_id,
        runtime=runtime,
        stream=True,
        verbose=False,
    )


@pytest.mark.parametrize("entry_point", INTERACTIVE_ENTRY_POINTS)
async def test_human_chat_question_pauses_until_answered(processing_tenant: str, entry_point: str) -> None:
    """Fails when a chat or Slack turn stops waiting for the user's answer."""
    call_id = f"call_{uuid.uuid4().hex[:12]}"
    with _entry_point(entry_point, processing_tenant, call_id=call_id) as entry:
        runtime = entry.runtime()
        assert runtime.client.interactive is True

        async def _answer(event: Event) -> None:
            if event.type != EventType.QUESTION_REQUIRED:
                return
            assert await get_question_manager().respond_to_question(
                request_id=event.content["id"],
                responder=_USER_ID,
                answers={"details": "Q3"},
            )

        events = await asyncio.wait_for(_drive("ask_question", _run_question(runtime), on_event=_answer), 30)

    types = _types(events)
    assert types.index(EventType.QUESTION_REQUIRED) < types.index(EventType.QUESTION_ANSWERED)
    result = _result(events)
    assert result["status"] == "answered"
    assert result["answers"] == {"details": "Q3"}


@pytest.mark.parametrize("entry_point", ("scheduled_handler", "unbound"))
async def test_unattended_question_returns_needs_user_response_without_waiting(
    processing_tenant: str, entry_point: str
) -> None:
    """Fails when a run with no interactive client registers a waiter or blocks on the 300 s timeout."""
    call_id = f"call_{uuid.uuid4().hex[:12]}"
    with _entry_point(entry_point, processing_tenant, call_id=call_id) as entry:
        runtime = entry.runtime()
        assert runtime.client.interactive is False
        started = time.monotonic()
        events = await asyncio.wait_for(_drive("ask_question", _run_question(runtime)), 30)
        elapsed = time.monotonic() - started

    assert elapsed < _NON_INTERACTIVE_BOUND_SECONDS, elapsed
    assert EventType.QUESTION_REQUIRED in _types(events)
    result = _result(events)
    assert result["status"] == "needs_user_response"
    [question] = [event for event in events if isinstance(event, Event) and event.type == EventType.QUESTION_REQUIRED]
    assert not await _question_is_pending(question.content["id"])


async def test_unbound_context_defaults_to_non_interactive() -> None:
    """Fails when a context nobody bound reports an interactive client."""
    assert is_interactive_client() is False
    assert resolve_interactive_client() is False
    assert RuntimeContext().interactive_client is None
    assert build_tool_runtime_context(call_id="call_unbound_default").client.interactive is False


async def test_async_job_question_returns_at_once_and_flags_the_inbox(processing_tenant: str) -> None:
    """Fails when a background job waits on a question or leaves no needs-reply inbox marker."""
    call_id = f"call_{uuid.uuid4().hex[:12]}"
    root_id = f"root_{uuid.uuid4().hex[:12]}"
    set_full_context_fixture(None, processing_tenant, _USER_ID)
    conversation = await ConversationService.create_conversation(owner_user_id=_USER_ID, title="interactivity")
    job_id = async_job_id(TOOL_ASYNC_JOB_ID_PREFIX, conversation.id, call_id)
    async with standalone_conversation_writer(
        conversation_id=conversation.id,
        call_id=root_id,
        parent_call_id=None,
        user_id=_USER_ID,
        message_id=None,
        agent_id=None,
    ) as run:
        assert run is not None
        with bind_response_root(root_id):
            seq = await ConversationService.reserve_conversation_part_seq_block(conversation.id, block_size=2)
            await ExecutionService.start_execution_part(
                call_id=call_id,
                conversation_id=conversation.id,
                tool_name="ask_question",
                part_type="tool_request",
                input_data={"questions": [_QUESTION]},
                parent_call_id=root_id,
                root_call_id=root_id,
                seq=seq,
                status="queued",
            )
            await create_job(
                job_id,
                _USER_ID,
                [{"tool_call_id": call_id, "tool_name": "ask_question", "input": {"questions": [_QUESTION]}}],
                JobMetadata(
                    operation="tool_async",
                    tenant_id=processing_tenant,
                    config={
                        "tool_call_id": call_id,
                        "tool_name": "ask_question",
                        "conversation_id": conversation.id,
                        "parent_call_id": root_id,
                        "root_call_id": root_id,
                    },
                ),
            )
            await drain_background_tasks()
            assert await settle_conversation_run(run_id=run.id, status="completed") is None
    with _entry_point("async_job", processing_tenant, call_id=call_id) as entry:
        assert entry.job_snapshot is not None
        assert entry.job_snapshot.client.interactive is False
        started = time.monotonic()
        await asyncio.wait_for(
            process_tool_job(
                job_id,
                tool_obj=ask_question.get(),
                raw_args=json.dumps({"questions": [_QUESTION]}),
                tool_call_id=call_id,
                tool_name="ask_question",
                conversation_id=conversation.id,
                message_id=None,
                parent_call_id=root_id,
                root_call_id=root_id,
                runtime_snapshot=entry.job_snapshot,
            ),
            30,
        )
        elapsed = time.monotonic() - started

    assert elapsed < _NON_INTERACTIVE_BOUND_SECONDS * 5, elapsed
    status = await get_status(job_id)
    assert status is not None
    assert status["status"] == "completed", status
    [item] = await get_results(job_id, offset=0, limit=10)
    assert item["result"]["status"] == "needs_user_response", item
    markers = await ConversationService.list_markers(conversation.id, user_id=_USER_ID, kind="needs_reply")
    assert [marker.state for marker in markers] == ["active"], markers
    assert markers[0].value["background"] is True
    assert not await _question_is_pending(markers[0].value["request_id"])


# write_file / edit_file store a new attachment and no longer gate on approval (#1683).
_APPROVAL_TOOLS: dict[str, tuple[Any, dict[str, Any]]] = {
    "edit_settings": (
        edit_settings,
        {"scope": "user", "changes": [{"path": "general.streamingEnabled", "value": False}]},
    ),
}


def _run_approval_tool(tool_name: str, runtime: ToolRuntimeContext) -> AsyncIterator[Any]:
    tool_handle, arguments = _APPROVAL_TOOLS[tool_name]
    return tool_handle.get().run(
        input=json.dumps(arguments),
        call_id=runtime.execution.call_id,
        runtime=runtime,
        stream=True,
        verbose=False,
    )


@pytest.mark.parametrize("entry_point", ("chat", "slack", "async_job"))
@pytest.mark.parametrize("tool_name", sorted(_APPROVAL_TOOLS))
async def test_approval_gated_tool_waits_for_the_owner_on_human_backed_paths(
    processing_tenant: str, entry_point: str, tool_name: str
) -> None:
    """Fails when an approval-gated tool skips its gate or runs its body after the owner denies it.

    The async job is non-interactive, yet its approval still pauses: it is an inbox
    item the delegating human resolves, not an in-turn prompt.
    """
    call_id = f"call_{uuid.uuid4().hex[:12]}"
    decisions: list[str] = []

    async def _deny(event: Event) -> None:
        if event.type != EventType.APPROVAL_REQUIRED:
            return
        decisions.append(event.content["id"])
        await get_approval_manager().respond_to_approval(
            event.content["id"],
            status=ApprovalStatus.DENIED,
            approver_id=_USER_ID,
            reason="interactivity integration test",
        )

    with _entry_point(entry_point, processing_tenant, call_id=call_id) as entry:
        runtime = entry.runtime()
        events = await asyncio.wait_for(_drive(tool_name, _run_approval_tool(tool_name, runtime), on_event=_deny), 30)

    types = _types(events)
    assert len(decisions) == 1, types
    assert types.index(EventType.APPROVAL_REQUIRED) < types.index(EventType.APPROVAL_DENIED)
    result = _result_after(events, EventType.APPROVAL_DENIED)
    assert result["executed"] is False
    assert result["terminal_outcome"] == "approval_denied"


@pytest.mark.parametrize("tool_name", sorted(_APPROVAL_TOOLS))
async def test_approval_gated_tool_holds_its_gate_under_a_scheduled_handler(
    processing_tenant: str, tool_name: str
) -> None:
    """Fails when a scheduled handler, which has nobody to approve, runs an approval-gated tool's body or parks an
    approval instead of failing fast."""
    call_id = f"call_{uuid.uuid4().hex[:12]}"
    with _entry_point("scheduled_handler", processing_tenant, call_id=call_id) as entry:
        stream = _run_approval_tool(tool_name, entry.runtime())
        events: list[Any] = []
        async for event in stream:
            events.append(event)
            if isinstance(event, Event) and event.type == EventType.APPROVAL_REQUIRED:
                break
        await stream.aclose()

    types = _types(events)
    assert EventType.APPROVAL_REQUIRED not in types, types
    assert EventType.DELTA not in types and EventType.END not in types, types
    [error] = [event for event in events if isinstance(event, Event) and event.type == EventType.ERROR]
    assert error.content["error_type"] == "APPROVAL_REQUIRES_INTERACTIVE_USER"


@pytest.mark.parametrize("tool_name", sorted(_APPROVAL_TOOLS))
async def test_approval_gated_tool_fails_fast_with_no_principal(processing_tenant: str, tool_name: str) -> None:
    """Fails when a run with no principal opens an approval nobody can own, or waits on it."""
    call_id = f"call_{uuid.uuid4().hex[:12]}"
    with _entry_point("unbound", processing_tenant, call_id=call_id) as entry:
        started = time.monotonic()
        events = await asyncio.wait_for(_drive(tool_name, _run_approval_tool(tool_name, entry.runtime())), 30)
        elapsed = time.monotonic() - started

    assert elapsed < _NON_INTERACTIVE_BOUND_SECONDS, elapsed
    types = _types(events)
    assert EventType.APPROVAL_REQUIRED not in types, types
    [error] = [event for event in events if isinstance(event, Event) and event.type == EventType.ERROR]
    assert error.content["error_message"] == f"{tool_name} requires an authenticated user."
