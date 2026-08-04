from __future__ import annotations

import pytest

from framework.agents.agent import Agent
from framework.agents.sub_agent import SubAgent
from framework.execution.runtime_context import AgentInvocationMode, RuntimeContext

pytestmark = [pytest.mark.unit, pytest.mark.fast]

_DIRECT_MARKER = '<agent_invocation mode="direct">'
_DELEGATED_MARKER = '<agent_invocation mode="delegated">'
_CHILD_CAPABILITY_MARKER = "<child_delegation_capability>"


def _content(agent: Agent, mode: AgentInvocationMode) -> str:
    return agent._build_system_messages(
        request_context=RuntimeContext(
            agent_invocation_mode=mode,
            system_prompt_override="<base>Neutral saved prompt</base>",
        )
    )[0]["content"]


def test_prompt_assembly_rejects_missing_invocation_mode() -> None:
    agent = Agent(name="InvocationContractAgent")

    with pytest.raises(ValueError, match="agent_invocation_mode.*required"):
        agent._build_system_messages(request_context=RuntimeContext())


def test_same_agent_renders_mutually_exclusive_invocation_overlays_without_leakage() -> None:
    agent = SubAgent(name="ReusableAgent", max_turns=7)

    direct_first = _content(agent, AgentInvocationMode.DIRECT)
    delegated = _content(agent, AgentInvocationMode.DELEGATED)
    direct_again = _content(agent, AgentInvocationMode.DIRECT)

    assert _DIRECT_MARKER in direct_first
    assert _DELEGATED_MARKER not in direct_first
    assert "live parent feedback" not in direct_first
    assert "7 tool-calling turns" not in direct_first
    assert direct_again == direct_first

    assert _DELEGATED_MARKER in delegated
    assert _DIRECT_MARKER not in delegated
    assert "live parent feedback" in delegated
    assert "7 tool-calling turns" in delegated


def test_direct_user_created_agent_uses_its_target_prompt_composition() -> None:
    agent = SubAgent(name="ConfiguredReusableAgent")
    agent._db_agent_id = "agent-db-id"

    content = agent._build_system_messages(
        request_context=RuntimeContext(
            agent_invocation_mode=AgentInvocationMode.DIRECT,
            prompt_configs={"agent-db-id": {"block_ids": ["answer_format"]}},
        )
    )[0]["content"]

    assert "<answer_format>" in content
    assert "<communication>" not in content
    assert _DIRECT_MARKER in content


@pytest.mark.parametrize("mode", list(AgentInvocationMode))
def test_child_delegation_guidance_depends_on_assigned_children_not_invocation_mode(
    mode: AgentInvocationMode,
) -> None:
    without_child = Agent(name="AgentWithoutChildren")
    with_child = Agent(name="AgentWithChildren")
    with_child.register_sub_agent(SubAgent(name="AssignedChild"))

    assert _CHILD_CAPABILITY_MARKER not in _content(without_child, mode)
    assert _CHILD_CAPABILITY_MARKER in _content(with_child, mode)
