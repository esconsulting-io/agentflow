"""Tools an agent can never use are not offered to it."""

from __future__ import annotations

import pytest

from framework.agents.agent import Agent
from framework.agents.sub_agent import SubAgent
from framework.agents.tool_executor import _background_child_context
from framework.execution.runtime_context import AgentInvocationMode, RuntimeContext
from framework.registry import tool_registry
import tools.basic.file_operations  # noqa: F401
import tools.internal.ask_question  # noqa: F401
import tools.internal.background_sub_agents  # noqa: F401
import tools.internal.retrieval  # noqa: F401

pytestmark = [pytest.mark.unit, pytest.mark.core]

_SUB_AGENT_CONTROLS = {"message_sub_agent", "get_sub_agent_progress", "stop_sub_agent"}


class _Worker(SubAgent):
    def __init__(self) -> None:
        super().__init__(name="CapabilityWorker", description="Delegated worker for visibility tests")


def _agent(*, with_sub_agent: bool) -> Agent:
    agent = Agent(name="CapabilityAgent", description="t", enable_reflection=False)
    for name in (*_SUB_AGENT_CONTROLS, "ask_question"):
        agent.register_tool(tool_registry.get_tool(name))
    if with_sub_agent:
        agent.register_sub_agent(_Worker())
    return agent


def _offered(agent: Agent, mode: AgentInvocationMode, *, interactive_client: bool = True) -> set[str]:
    definitions = agent._resolve_selected_tool_definitions(
        None,
        request_context=RuntimeContext(agent_invocation_mode=mode, interactive_client=interactive_client),
    )
    return agent._tool_names_from_definitions(definitions)


def test_sub_agent_controls_are_offered_only_to_agents_with_sub_agents() -> None:
    """The controls only act on background tasks this agent's own sub-agents run."""
    assert _offered(_agent(with_sub_agent=True), AgentInvocationMode.DIRECT) >= _SUB_AGENT_CONTROLS
    assert not _SUB_AGENT_CONTROLS & _offered(_agent(with_sub_agent=False), AgentInvocationMode.DIRECT)


def test_only_a_child_that_cannot_reach_the_user_loses_user_prompting_tools() -> None:
    """A blocking in-process child streams its questions to the parent's client; a background child cannot.

    Extensions grant ask_question to delegated specialists (for example an
    email or meetings agent) that ask the user through the SPA while their
    parent waits on them.
    """
    agent = _agent(with_sub_agent=True)

    assert "ask_question" in _offered(agent, AgentInvocationMode.DIRECT)
    assert "ask_question" in _offered(agent, AgentInvocationMode.DELEGATED)
    assert "ask_question" not in _offered(agent, AgentInvocationMode.DELEGATED, interactive_client=False)


def test_a_background_child_runs_without_user_prompting_tools() -> None:
    """The run context shipped to a background sub-agent job marks the child non-interactive."""
    parent = RuntimeContext(agent_invocation_mode=AgentInvocationMode.DIRECT)
    child = parent.for_child_agent()

    background = RuntimeContext.from_payload(_background_child_context(child).to_payload())

    assert child.interactive_client is True
    assert background.agent_invocation_mode is AgentInvocationMode.DELEGATED
    definitions = _agent(with_sub_agent=True)._resolve_selected_tool_definitions(None, request_context=background)
    assert "ask_question" not in _agent(with_sub_agent=True)._tool_names_from_definitions(definitions)


def test_retrieval_mode_filters_actual_assigned_tools_without_widening_selection() -> None:
    agent = _agent(with_sub_agent=False)
    for name in ("retrieval", "read_kb_document"):
        agent.register_tool(tool_registry.get_tool(name))
    agent.config.retrieval_mode = "automatic"
    assert agent.resolve_selected_tool_names(None) == {"ask_question"}
    context = RuntimeContext(retrieval_mode="tool_calls")
    assert agent.resolve_selected_tool_names(None, request_context=context) == {
        "ask_question",
        "retrieval",
        "read_kb_document",
    }
    assert agent.resolve_selected_tool_names([], request_context=context) == set()
    assert agent.resolve_selected_tool_names(["ask_question"], request_context=context) == {"ask_question"}


@pytest.mark.parametrize(
    ("mode", "interactive", "expected"),
    [
        (AgentInvocationMode.DIRECT, True, False),
        (AgentInvocationMode.DELEGATED, True, False),
        (AgentInvocationMode.DELEGATED, False, True),
    ],
)
def test_parent_messaging_is_offered_only_in_noninteractive_child_runs(mode, interactive, expected) -> None:
    agent = _agent(with_sub_agent=False)
    agent.register_tool(tool_registry.get_tool("message_parent"))
    assert ("message_parent" in _offered(agent, mode, interactive_client=interactive)) is expected
