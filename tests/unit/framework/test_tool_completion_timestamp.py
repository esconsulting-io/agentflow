"""A tool's recorded completion time is when the tool finished.

The executor outboxes the completion write, so the row is applied later — by a
worker, under whatever backlog exists. ``complete_execution_part`` used to stamp
its own ``utc_now_naive()`` at that point, which folded the queue lag into the
row's ``duration_ms``. That is the one number a reader trusts for "how long did
this tool take", and it was wrong by however backed up the outbox was.

The executor already measured the truth as ``tool_timing_ms`` in
``extra_metadata`` and nothing rendered it.
"""

from datetime import datetime, timedelta
import json
from typing import Any

import pytest

from framework.agents._models import LLMCallOverrides
from framework.agents.message_seq import SEQ_KEY
from framework.agents.tool_executor import ToolExecutor
from framework.models.enums import ExecutionType
from framework.models.executable import Event, EventType, ExecutionContext
from framework.utils.kwargs_utils import build_call_id

pytestmark = pytest.mark.unit


class _EchoTool:
    """Mirrors the executor's real tool surface: id, role, display metadata, and
    a ``run`` returning an async generator — a looser stub silently takes the
    executor's failure path instead of the one under test."""

    id = "tool_echo"
    name = "echo"
    role = ExecutionType.TOOL
    auth = None
    supports_async = False

    def get_display_metadata(self):
        return {}

    def run(self, **kwargs):
        async def _events():
            yield Event.end(call_id=kwargs["call_id"], result={"ok": True})

        return _events()


class _EchoToolManager:
    def __init__(self) -> None:
        self.agent_name = "stub"
        self._tool = _EchoTool()

    def get_tool(self, _name: str):
        return self._tool

    def resolve_tool_name(self, name: str) -> str:
        return name

    def has_approval_override(self, _name: str) -> bool:
        return False

    def get_locked_arguments(self, _name: str) -> dict:
        return {}

    def has_execution_timeout_override(self, _name: str) -> bool:
        return False


class _PassthroughMemoryManager:
    def __init__(self) -> None:
        from framework.agents.conversation_memory import MemoryConfig

        self.config = MemoryConfig()

    async def manage_conversation_history(self, history, **_kwargs):
        return history


def _context() -> ExecutionContext:
    return ExecutionContext(
        call_id=build_call_id("agent"),
        root_call_id="root",
        conversation_id="conv_tool_completion",
        message_id="m1",
        conversation_history=[{"role": "user", "content": "u1", SEQ_KEY: 1}],
    )


async def _capture_outbox_payloads(monkeypatch) -> list[dict[str, Any]]:
    """Run one tool through the executor and return what it enqueued."""
    payloads: list[dict[str, Any]] = []

    async def _fake_enqueue(handler_name: str, payload: dict[str, Any], **_kwargs):
        payloads.append({"handler": handler_name, **payload})

    monkeypatch.setattr("framework.agents.tool_executor.enqueue_outbox", _fake_enqueue)

    # The completion is only outboxed once the request row exists, so the start
    # write has to succeed for the path under test to run at all.
    async def _fake_start_execution_part(**_kwargs):
        return None

    monkeypatch.setattr(
        "framework.agents.tool_executor.ExecutionService.start_execution_part",
        _fake_start_execution_part,
    )

    executor = ToolExecutor(
        tool_manager=_EchoToolManager(),  # type: ignore[arg-type]
        memory_manager=_PassthroughMemoryManager(),  # type: ignore[arg-type]
        agent_name="TestAgent",
    )
    tool_call = {"id": "call_echo", "type": "function", "function": {"name": "echo", "arguments": json.dumps({})}}
    events: list[Event] = []
    async for event in executor.execute(tool_calls=[tool_call], context=_context(), params=LLMCallOverrides()):
        events.append(event)

    # The stub must be faithful enough that the tool actually runs. An
    # incomplete one takes the executor's failure path, and a test asserting
    # only on what happens either way passes while covering nothing — which is
    # the state test_history_compaction_trigger.py is in today.
    errors = [event for event in events if event.type == EventType.ERROR]
    assert not errors, f"the tool failed, so this exercises the error path: {[e.content for e in errors]}"
    return payloads


@pytest.mark.asyncio
async def test_tool_completion_is_stamped_by_the_executor_not_the_outbox_worker(monkeypatch):
    """The payload must carry the completion instant, or the worker invents one."""
    before = datetime.utcnow() - timedelta(seconds=1)
    payloads = await _capture_outbox_payloads(monkeypatch)
    after = datetime.utcnow() + timedelta(seconds=1)

    completions = [p for p in payloads if p["handler"] == "complete_execution_part"]
    assert completions, f"no completion was outboxed; saw {[p['handler'] for p in payloads]}"

    stamped = completions[0].get("completed_at")
    assert stamped is not None, "completion carries no timestamp, so the worker will stamp apply time"
    parsed = datetime.fromisoformat(stamped).replace(tzinfo=None)
    assert before <= parsed <= after
