"""ToolExecutor persists per-call Gemini thought signatures.

The agent stream loop splits LiteLLM's id-embedded Gemini thought signature
onto each tool call's ``provider_specific_fields``. ToolExecutor must write
it to that call's tool_request row (``extra_metadata["thought_signature"]``)
so history rebuilds can replay it, and the in-memory assistant message must
carry the same tool_calls so the run's next Gemini request resends it.
"""

import json
from unittest.mock import AsyncMock, patch

import pytest

from framework.agents.tool_executor import ToolExecutor
from framework.models.enums import ExecutionType
from framework.models.executable import Event, ExecutionContext

pytestmark = [
    pytest.mark.core,
    pytest.mark.unit,
]

SIGNATURE = "EsoBCkgIDhABGAIiP2J"


class _FakeMemoryManager:
    async def manage_conversation_history(self, history, **_kwargs):
        return history


class _FakeTool:
    name = "search_web"
    role = ExecutionType.TOOL
    auth = "service"
    supports_async = True
    icon = None
    icon_color = None
    animation_type = None
    inferred_content_type = "json"
    label = "search_web"
    description = None
    source_type = None

    def get_display_metadata(self):
        return {}

    async def run(self, **kwargs):
        yield Event.end(call_id=kwargs["call_id"], result={"ok": True})


class _FakeToolManager:
    def resolve_tool_name(self, name):
        return name

    def get_tool(self, name):
        if name == "search_web":
            return _FakeTool()
        return None

    def get_effective_approval_config(self, tool_name):
        return None

    def has_approval_override(self, tool_name):
        return False

    def get_approval_override(self, tool_name):
        return None

    def get_locked_arguments(self, tool_name):
        return {}

    def has_execution_timeout_override(self, tool_name):
        return False


@pytest.mark.asyncio
async def test_thought_signature_persisted_per_tool_request_row_and_kept_in_memory():
    executor = ToolExecutor(
        tool_manager=_FakeToolManager(),
        memory_manager=_FakeMemoryManager(),
        agent_name="MainAgent",
    )
    context = ExecutionContext(
        call_id="agent_root_sig",
        root_call_id="agent_root_sig",
        conversation_id="conv_sig",
        message_id="msg_sig",
    )
    tool_calls = [
        {
            "id": "tool_call_signed",
            "type": "function",
            "function": {"name": "search_web", "arguments": json.dumps({"query": "a", "blocking": True})},
            "provider_specific_fields": {"thought_signature": SIGNATURE},
        },
        {
            "id": "tool_call_bare",
            "type": "function",
            "function": {"name": "search_web", "arguments": json.dumps({"query": "b", "blocking": True})},
        },
    ]

    with (
        patch(
            "framework.services.execution_service.ExecutionService.start_execution_part",
            new=AsyncMock(),
        ) as start_mock,
        patch("framework.agents.tool_executor.enqueue_outbox", new=AsyncMock(return_value="outbox_row_1")),
    ):
        async for _ in executor.execute(tool_calls=tool_calls, context=context, content="hi"):
            pass

    extra_by_call_id = {call.kwargs["call_id"]: call.kwargs["extra_metadata"] for call in start_mock.await_args_list}
    assert extra_by_call_id["tool_call_signed"] == {"thought_signature": SIGNATURE}
    assert extra_by_call_id["tool_call_bare"] is None

    # The in-memory assistant message carries the same tool_calls dicts, so
    # the run's next request replays the signature without a DB rebuild.
    assistant_msg = next(msg for msg in context.conversation_history if msg.get("tool_calls"))
    signed, bare = assistant_msg["tool_calls"]
    assert signed["provider_specific_fields"] == {"thought_signature": SIGNATURE}
    assert "provider_specific_fields" not in bare
