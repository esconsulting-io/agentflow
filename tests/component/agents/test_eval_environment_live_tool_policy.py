"""Eval environments decide which unmocked tools and sub-agents may execute live.

Drives the real ToolExecutor with a real parent Agent, real Tool and SubAgent instances, and the packaged ``core`` and
``demo`` environment files. Only execution-part persistence is stubbed.
"""

from __future__ import annotations

import json
import re
from typing import Any
from unittest.mock import AsyncMock

import pytest

from framework.agents.agent import Agent
from framework.agents.sub_agent import SubAgent
from framework.agents.tool_executor import ToolExecutor
from framework.evals import dispatcher
from framework.execution.runtime_context import RuntimeContext
from framework.models.enums import MessageRole
from framework.models.executable import Event, ExecutionContext
from framework.tools.tool import Tool
from tests.fixtures.tenant_model_policy import platform_model_policy, use_tenant_model_policy
from tests.unit.framework.eval_environment_test_support import install_in_memory_eval_environment_dispatcher

pytestmark = [pytest.mark.core, pytest.mark.mock_only]


@pytest.fixture(autouse=True)
def _tenant_model_policy(monkeypatch: pytest.MonkeyPatch) -> None:
    use_tenant_model_policy(
        monkeypatch, platform_model_policy(enabled={"openai/gpt-5.4", "openai/gpt-5.4-mini"}), tenant_id="tenant-a"
    )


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
    async def update_contact_account(contact_id: str, account_id: str) -> str:
        live_calls.append("update_contact_account")
        return f"live moved {contact_id} to {account_id}"

    async def search_current_conversation(label: str) -> str:
        live_calls.append("search_current_conversation")
        return f"live link {label}"

    async def get_record(object_type: str, record_id: str) -> dict[str, Any]:
        raise AssertionError("a mocked tool must not execute live")

    parent = Agent(
        name="EvalParent", description="Parent agent for eval policy tests", llm_config={"model": "openai/gpt-5.4"}
    )
    for func in (update_contact_account, search_current_conversation, get_record):
        parent.register_tool(
            Tool(name=func.__name__, description=func.__name__, func=func, strict_runtime_contract=True)
        )
    parent.register_sub_agent(_RecordingSubAgent("SnowflakeAgent", live_calls))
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
        request_context=RuntimeContext(eval_environment=eval_environment),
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
    monkeypatch.setattr("framework.agents.tool_executor.enqueue_outbox", AsyncMock(return_value="outbox"))
    monkeypatch.setattr(
        "framework.agents.tool_executor.ExecutionService.start_execution_part", AsyncMock(return_value=None)
    )
    yield
    dispatcher.reset_eval_environment_runtime_for_testing()


def _context(conversation_id: str) -> ExecutionContext:
    return ExecutionContext(call_id="parent", conversation_id=conversation_id, conversation_history=[])


@pytest.mark.asyncio
async def test_core_refuses_unlisted_tools_and_sub_agents_and_names_the_environment_alternatives():
    """Fails when an unmocked tool or sub-agent reaches tenant data in an environment with a live-tool allowlist.

    Paid run eval_c1f8b42b467d42a9a3d4e46d: update_contact_account wrote to the tenant's CRM for mocked records, and
    SnowflakeAgent queried the warehouse from an eval.
    """
    # The refused tool must stay unmocked: #1652 mocked search_transcripts, which this test first used.
    assert not dispatcher.eval_environment_includes_tool("core", "update_contact_account")
    live_calls: list[str] = []
    executor = _executor(_parent_agent(live_calls))
    context = _context("core-live-policy")
    update_arguments = {"contact_id": "contact-lisa-hammond", "account_id": "acct-globex"}

    await _run(
        executor,
        [
            _call("update_contact_account", "update", update_arguments),
            _call("SnowflakeAgent", "snowflake", {"message": "List the account tables"}),
            _call("search_current_conversation", "link", {"label": "Eval"}),
        ],
        eval_environment="core",
        context=context,
    )
    await _run(
        executor,
        [_call("update_contact_account", "update-again", update_arguments)],
        eval_environment="core",
        context=context,
    )

    results = _tool_results(context)
    assert live_calls == ["search_current_conversation"]
    assert results["link"] == "live link Eval"
    assert [results[call_id]["error_type"] for call_id in ("update", "snowflake")] == [
        "EVAL_ENVIRONMENT_TOOL_UNAVAILABLE",
        "EVAL_ENVIRONMENT_TOOL_UNAVAILABLE",
    ]
    assert _named_tools(results["update"]["error_message"]) == [
        "update_contact_account",
        "generate_account_recommendations",
        "get_account_activity_timeline",
        "get_account_health",
        "get_account_information",
        "get_contact_activity_timeline",
        "get_contact_information",
        "update_account_owner",
    ]
    assert _named_tools(results["snowflake"]["error_message"]) == [
        "SnowflakeAgent",
        "generate_account_recommendations",
        "get_account_activity_timeline",
        "get_account_health",
        "get_account_information",
        "update_account_owner",
    ]
    # An identical retry is answered from the run's failed-call memory, carrying the refusal forward.
    retry = results["update-again"]
    assert (retry["error_type"], retry["previous_error_type"], retry["previous_error_message"]) == (
        "RepeatedFailedToolCall",
        "EVAL_ENVIRONMENT_TOOL_UNAVAILABLE",
        results["update"]["error_message"],
    )


@pytest.mark.asyncio
async def test_environment_without_live_tools_keeps_every_unmocked_call_live():
    """Fails when the allowlist is applied to an environment that declares none (demo's mixed live/mock runs)."""
    live_calls: list[str] = []
    executor = _executor(_parent_agent(live_calls))
    context = _context("demo-live-policy")

    await _run(
        executor,
        [
            _call(
                "update_contact_account", "update", {"contact_id": "contact-lisa-hammond", "account_id": "acct-globex"}
            )
        ],
        eval_environment="demo",
        context=context,
    )

    assert live_calls == ["update_contact_account"]
    assert _tool_results(context) == {"update": "live moved contact-lisa-hammond to acct-globex"}
