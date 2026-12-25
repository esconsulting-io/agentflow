"""Tools an agent can never use are not offered to it."""

from __future__ import annotations

import pytest

from agentflow_core.agents.agent import Agent
from agentflow_core.agents.sub_agent import SubAgent
from agentflow_core.agents.tool_executor import ToolExecutor
from agentflow_core.agents.tool_runners import _background_child_context
import agentflow_core.bundled.tools.attachments.view_file  # noqa: F401
import agentflow_core.bundled.tools.conversations.message_agent  # noqa: F401
import agentflow_core.bundled.tools.internal.ask_question  # noqa: F401
import agentflow_core.bundled.tools.internal.background_sub_agents  # noqa: F401
import agentflow_core.bundled.tools.internal.retrieval  # noqa: F401
import agentflow_core.bundled.tools.knowledge.read_kb_document  # noqa: F401
from agentflow_core.execution.runtime_context import AgentInvocationMode, RuntimeContext
import agentflow_core.first_party.builtins.attachment_reads  # noqa: F401
from agentflow_core.tools.registry import tool_registry

_SUB_AGENT_CONTROLS = {"get_agent_progress", "stop_agent"}


class _Worker(SubAgent):
    def __init__(self) -> None:
        super().__init__(name="CapabilityWorker", description="Delegated worker for visibility tests")


def _agent(*, with_sub_agent: bool) -> Agent:
    agent = Agent(name="CapabilityAgent", description="t")
    for name in (*_SUB_AGENT_CONTROLS, "ask_question"):
        agent.register_tool(tool_registry.get_tool(name))
    if with_sub_agent:
        agent.register_sub_agent(_Worker())
    return agent


def _offered(agent: Agent, mode: AgentInvocationMode, *, interactive_client: bool = True) -> set[str]:
    definitions = agent._resolve_selected_tool_definitions(
        None,
        request_context=RuntimeContext(
            memory_enabled=True, agent_invocation_mode=mode, interactive_client=interactive_client
        ),
    )
    return agent._tool_names_from_definitions(definitions)


def test_task_controls_require_children_but_chat_messaging_does_not() -> None:
    """Task controls need owned children; chat-to-chat messages need no sub-agent relationship."""
    for with_sub_agent in (False, True):
        agent = _agent(with_sub_agent=with_sub_agent)
        agent.register_tool(tool_registry.get_tool("message_agent"))
        offered = _offered(agent, AgentInvocationMode.DIRECT)
        assert "message_agent" in offered
        assert offered & _SUB_AGENT_CONTROLS == (_SUB_AGENT_CONTROLS if with_sub_agent else set())


@pytest.mark.parametrize("interactive_client", [True, False])
@pytest.mark.parametrize("selected_tools", [None, ["ask_question"]])
def test_delegated_question_grants_cannot_bypass_conversation_ownership(
    interactive_client: bool,
    selected_tools: list[str] | None,
) -> None:
    """Existing saved/extension grants and explicit selections cannot let a child prompt the user."""
    agent = _agent(with_sub_agent=True)
    context = RuntimeContext(
        memory_enabled=True,
        agent_invocation_mode=AgentInvocationMode.DELEGATED,
        interactive_client=interactive_client,
    )
    definitions = agent._resolve_selected_tool_definitions(selected_tools, request_context=context)
    allowed_names = agent._tool_names_from_definitions(definitions)
    assert "ask_question" not in allowed_names
    executor = ToolExecutor(
        tool_manager=agent.tool_manager,
        memory_manager=agent.memory_manager,
        agent_name=agent.name,
        allowed_tool_names=allowed_names,
    )
    with pytest.raises(ValueError, match="Tool 'ask_question' is not available in this execution scope"):
        executor._resolve_tool_call_for_execution(tool_name="ask_question")

    # Reusing the same agent for a direct conversation must not lose its saved grant.
    assert "ask_question" in _offered(agent, AgentInvocationMode.DIRECT, interactive_client=interactive_client)


def test_a_background_child_runs_without_user_prompting_tools() -> None:
    """The run context shipped to a background sub-agent job marks the child non-interactive."""
    parent = RuntimeContext(
        memory_enabled=True, agent_invocation_mode=AgentInvocationMode.DIRECT, interactive_client=True
    )
    child = parent.for_child_agent()

    background = RuntimeContext.from_payload(_background_child_context(child, task_id="sub_agent_call_1").to_payload())

    assert child.interactive_client is True
    assert background.agent_invocation_mode is AgentInvocationMode.DELEGATED
    definitions = _agent(with_sub_agent=True)._resolve_selected_tool_definitions(None, request_context=background)
    assert "ask_question" not in _agent(with_sub_agent=True)._tool_names_from_definitions(definitions)


def test_assigned_knowledge_tools_respect_explicit_selection() -> None:
    agent = _agent(with_sub_agent=False)
    for name in ("retrieval", "read_kb_document", "view_file"):
        agent.register_tool(tool_registry.get_tool(name))
    assert agent.resolve_selected_tool_names(None) == {"ask_question", "view_file", "retrieval", "read_kb_document"}
    context = RuntimeContext(memory_enabled=True)
    assert agent.resolve_selected_tool_names(None, request_context=context) == {
        "ask_question",
        "retrieval",
        "read_kb_document",
        "view_file",
    }
    assert agent.resolve_selected_tool_names([], request_context=context) == set()
    assert agent.resolve_selected_tool_names(["ask_question"], request_context=context) == {"ask_question"}


def test_attachment_view_remains_callable_when_kb_search_is_disabled():
    agent = _agent(with_sub_agent=False)
    agent.register_tool(tool_registry.get_tool("view_file"))
    agent.register_tool(tool_registry.get_tool("retrieval"))
    context = RuntimeContext(memory_enabled=True, knowledge_bases=[])
    offered = agent.resolve_selected_tool_names(None, request_context=context)
    assert offered == {"ask_question", "view_file"}
    executor = ToolExecutor(
        tool_manager=agent.tool_manager,
        memory_manager=agent.memory_manager,
        agent_name=agent.name,
        allowed_tool_names=offered,
    )
    executor._resolve_tool_call_for_execution(tool_name="view_file")
    with pytest.raises(ValueError, match="Tool 'retrieval' is not available"):
        executor._resolve_tool_call_for_execution(tool_name="retrieval")


def test_isolated_catalog_only_advertises_executable_tools(monkeypatch):
    agent = _agent(with_sub_agent=False)
    agent.register_tool(tool_registry.get_tool("view_file"))
    monkeypatch.setattr(agent.tool_manager.get_tool("view_file"), "side_effects", "once")
    context = RuntimeContext(memory_enabled=True, tool_effects_mode="isolated")
    assert agent.resolve_selected_tool_names(None, request_context=context) == {"ask_question"}
    context.tool_effects_mode = "live"
    assert "view_file" in agent.resolve_selected_tool_names(None, request_context=context)
