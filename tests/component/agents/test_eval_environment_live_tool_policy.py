"""Eval environments decide which unmocked tools and sub-agents may execute live.

Exercises catalog selection and execution with real tools and sub-agents in the packaged ``generic`` and
``demo`` environment files. Only execution-part persistence is stubbed.
"""

from __future__ import annotations

import json
import re
from typing import Any
from unittest.mock import AsyncMock

import pytest

from agentflow_core.agents.agent import Agent
from agentflow_core.agents.sub_agent import SubAgent
from agentflow_core.agents.tool_executor import ToolExecutor
from agentflow_core.context.message_roles import MessageRole
from agentflow_core.evals import dispatcher
from agentflow_core.execution.runtime_context import RuntimeContext
from agentflow_core.models.executable import Event, ExecutionContext
from agentflow_core.tools.tool import Tool
from tests.unit.framework.eval_environment_test_support import install_in_memory_eval_environment_dispatcher

pytestmark = pytest.mark.usefixtures("gpt_5_4_model_policy_for_tenant_a")


class _RecordingSubAgent(SubAgent):
    def __init__(self, name: str, live_calls: list[str]) -> None:
        super().__init__(name=name, description="Queries a live system")
        self._live_calls = live_calls

    async def _do(self, _input: str, context: ExecutionContext, **_kwargs):  # type: ignore[override]
        self._live_calls.append(self.name)
        yield Event.delta(
            call_id=context.call_id,
            content="live rows",
            parent_call_id=context.parent_call_id,
            root_call_id=context.root_call_id,
            metadata=context.metadata,
        )


def _parent_agent(live_calls: list[str]) -> Agent:
    async def delete_wiki(path: str) -> str:
        live_calls.append("delete_wiki")
        return f"live deleted {path}"

    async def search_current_conversation(label: str) -> str:
        live_calls.append("search_current_conversation")
        return f"live link {label}"

    async def recall_memory(query: str) -> dict[str, Any]:
        raise AssertionError("a mocked tool must not execute live")

    parent = Agent(
        name="EvalParent", description="Parent agent for eval policy tests", llm_config={"model": "openai/gpt-5.4"}
    )
    for func in (delete_wiki, search_current_conversation, recall_memory):
        parent.register_tool(Tool(name=func.__name__, description=func.__name__, func=func))
    parent.register_sub_agent(_RecordingSubAgent("WarehouseAgent", live_calls))
    return parent


def _call(name: str, call_id: str, arguments: dict[str, Any]) -> dict[str, Any]:
    return {"id": call_id, "type": "function", "function": {"name": name, "arguments": json.dumps(arguments)}}


def _executor(parent: Agent) -> ToolExecutor:
    # One executor spans an agent run, as in Agent._do, so it remembers the run's failed calls.
    return ToolExecutor(tool_manager=parent.tool_manager, memory_manager=parent.memory_manager, agent_name=parent.name)


async def _run(
    executor: ToolExecutor, calls: list[dict[str, Any]], *, eval_environment: str, context: ExecutionContext
) -> None:
    async for _event in executor.execute(
        tool_calls=calls,
        context=context,
        request_context=RuntimeContext(memory_enabled=True, eval_environment=eval_environment),
    ):
        pass


def _tool_results(context: ExecutionContext) -> dict[str, Any]:
    """The tool results the model reads on its next turn, by tool call id."""
    return {
        message["tool_call_id"]: json.loads(message["content"])
        for message in context.conversation_history
        if message.get("role") == MessageRole.TOOL
    }


def _named_tools(message: str) -> list[str]:
    return re.findall(r"`([^`]+)`", message)


@pytest.fixture(autouse=True)
def _environment_runtime(monkeypatch: pytest.MonkeyPatch):
    dispatcher.reset_eval_environment_runtime_for_testing()
    install_in_memory_eval_environment_dispatcher(monkeypatch)
    monkeypatch.setattr("agentflow_core.agents.tool_executor.enqueue_outbox", AsyncMock(return_value="outbox"))
    monkeypatch.setattr(
        "agentflow_core.agents.tool_executor.ExecutionService.start_execution_part", AsyncMock(return_value=None)
    )
    yield
    dispatcher.reset_eval_environment_runtime_for_testing()


def _context(conversation_id: str) -> ExecutionContext:
    return ExecutionContext(call_id="parent", conversation_id=conversation_id, conversation_history=[])


@pytest.mark.parametrize(
    ("environment", "expected"),
    [
        ("generic", {"search_current_conversation", "recall_memory"}),
        ("tool_selection", set()),
        ("demo", {"delete_wiki", "WarehouseAgent", "search_current_conversation", "recall_memory"}),
    ],
)
def test_eval_catalog_includes_only_executable_tools_and_sub_agents(environment, expected):
    agent = _parent_agent([])
    definitions = agent._resolve_selected_tool_definitions(
        None, request_context=RuntimeContext(eval_environment=environment, memory_enabled=True)
    )
    assert {item["function"]["name"] for item in definitions} == expected


@pytest.mark.asyncio
async def test_environment_refuses_unlisted_tools_and_sub_agents_and_names_the_environment_alternatives():
    """Fails when an unmocked tool or sub-agent reaches tenant data in an environment with a live-tool allowlist."""
    assert not dispatcher.eval_environment_includes_tool("generic", "delete_wiki")
    live_calls: list[str] = []
    executor = _executor(_parent_agent(live_calls))
    context = _context("generic-live-policy")
    delete_arguments = {"path": "projects/launch.md"}

    await _run(
        executor,
        [
            _call("delete_wiki", "delete", delete_arguments),
            _call("WarehouseAgent", "warehouse", {"message": "List the memory tables"}),
            _call("search_current_conversation", "link", {"label": "Eval"}),
        ],
        eval_environment="generic",
        context=context,
    )
    await _run(
        executor,
        [_call("delete_wiki", "delete-again", delete_arguments)],
        eval_environment="generic",
        context=context,
    )

    results = _tool_results(context)
    assert live_calls == ["search_current_conversation"]
    assert results["link"] == "live link Eval"
    assert [results[call_id]["error_type"] for call_id in ("delete", "warehouse")] == [
        "EVAL_ENVIRONMENT_TOOL_UNAVAILABLE",
        "EVAL_ENVIRONMENT_TOOL_UNAVAILABLE",
    ]
    assert _named_tools(results["delete"]["error_message"]) == ["delete_wiki", "edit_wiki", "load_wiki", "write_wiki"]
    assert _named_tools(results["warehouse"]["error_message"]) == [
        "WarehouseAgent",
        "forget_memory",
        "recall_memory",
        "save_memory",
    ]
    # An identical retry is evaluated again and refused the same way.
    retry = results["delete-again"]
    assert (retry["error_type"], retry["error_message"]) == (
        "EVAL_ENVIRONMENT_TOOL_UNAVAILABLE",
        results["delete"]["error_message"],
    )


@pytest.mark.asyncio
async def test_environment_without_live_tools_keeps_every_unmocked_call_live():
    """Fails when the allowlist is applied to an environment that declares none (demo's mixed live/mock runs)."""
    live_calls: list[str] = []
    executor = _executor(_parent_agent(live_calls))
    context = _context("demo-live-policy")

    await _run(
        executor,
        [_call("delete_wiki", "delete", {"path": "projects/launch.md"})],
        eval_environment="demo",
        context=context,
    )

    assert live_calls == ["delete_wiki"]
    assert _tool_results(context) == {"delete": "live deleted projects/launch.md"}
