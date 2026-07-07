"""Structural prompt rendering tests.

These tests protect prompt wiring without snapshotting the prose of every
agent's rendered system prompt.
"""

from __future__ import annotations

import pytest

from agents import register_agent_implementations
from config.settings import MAIN_AGENT_NAME
from framework.agents.agent_factory import AgentFactory
from framework.agents.sub_agent import SubAgent
from framework.models.enums import ExecutionType
from framework.prompts import build_prompt
from framework.prompts.block_registry import prompt_block_registry
from tools.internal.ask_question import _QUESTION_AGENT_NAMES

pytestmark = [pytest.mark.unit, pytest.mark.smoke]

_DEFAULT_PROMPT_NAME = "default"
_GLOBAL_PROTOCOL_TAGS = (
    "communication",
    "instructions",
    "answer_format",
    "tool_guidance",
    "cached_results",
    "mentions",
    "citations",
    "error_handling",
)


@pytest.fixture(scope="module", autouse=True)
def _ensure_agents_registered() -> None:
    register_agent_implementations()


def _registered_agent_names() -> list[str]:
    return sorted(AgentFactory.list_implementations())


def _sub_agent_names() -> list[str]:
    return sorted(
        name
        for name, implementation in AgentFactory.list_implementations().items()
        if issubclass(implementation, SubAgent)
    )


def _role(agent_name: str) -> ExecutionType | None:
    if agent_name == _DEFAULT_PROMPT_NAME:
        return None
    implementation = AgentFactory.list_implementations()[agent_name]
    return ExecutionType.SUB_AGENT if issubclass(implementation, SubAgent) else ExecutionType.AGENT


def _resolve_system_prompt(agent_name: str) -> str:
    """Mirror ``PromptMixin.system_prompt``'s decorator-aware resolution."""
    impl = AgentFactory.list_implementations().get(agent_name)
    config = getattr(impl, "_agent_config", None) if impl is not None else None
    decorated = getattr(config, "system_prompt", None)
    if isinstance(decorated, str) and decorated:
        return decorated
    return build_prompt(agent_name=agent_name, role=_role(agent_name)).prompt


def _assert_tags_once_in_order(prompt: str, tags: tuple[str, ...]) -> None:
    cursor = -1
    for tag in tags:
        open_tag = f"<{tag}>"
        close_tag = f"</{tag}>"
        assert prompt.count(open_tag) == 1
        assert prompt.count(close_tag) == 1
        position = prompt.index(open_tag)
        assert position > cursor
        cursor = position


def test_registered_agents_render_non_empty_prompts() -> None:
    for agent_name in (*_registered_agent_names(), _DEFAULT_PROMPT_NAME):
        prompt = _resolve_system_prompt(agent_name)

        assert prompt.strip()
        assert "\x00" not in prompt


def test_global_protocol_blocks_render_once_in_order_for_every_prompt() -> None:
    for agent_name in (*_registered_agent_names(), _DEFAULT_PROMPT_NAME):
        _assert_tags_once_in_order(_resolve_system_prompt(agent_name), _GLOBAL_PROTOCOL_TAGS)


def test_main_agent_prompt_keeps_root_only_blocks() -> None:
    prompt = _resolve_system_prompt(MAIN_AGENT_NAME)

    assert "<sub_agents_overview>" in prompt
    assert "<ui>" in prompt
    assert "<sub_agent_context>" not in prompt


def test_main_agent_prompt_single_homes_cache_and_task_protocols() -> None:
    prompt = _resolve_system_prompt(MAIN_AGENT_NAME)

    assert prompt.count("<cache_handoff") == 1
    assert prompt.count("<cache_summary>") == 1
    assert prompt.count("<tasks_table") == 1
    assert prompt.count("Use `<tasks>` only for a short chat transcript list") == 1


def test_main_agent_prompt_single_sources_repeated_rules() -> None:
    prompt = _resolve_system_prompt(MAIN_AGENT_NAME)

    assert prompt.count("Do not put raw UUIDs or internal IDs in narrative prose") == 1
    assert "IDs belong inside XML components, not in prose" not in prompt
    assert prompt.count("produce the draft artifact by default") == 1
    assert "Draft artifacts are the default for outbound actions" not in prompt
    assert prompt.count("The parent should call `get_cached_result` only when final synthesis needs the full rows") == 1
    assert prompt.count("For display-only views") == 1
    assert "For display-only requests" not in prompt
    assert prompt.count("raw tool result") == 1
    assert prompt.count("Never return an empty response") == 1
    assert "Never respond with only an acknowledgment" not in prompt
    assert prompt.count("emit all tool calls in a single response") == 1
    assert "same tool-call batch" not in prompt
    assert prompt.count("Approval timeout") == 1


def test_sub_agent_prompts_keep_worker_context_without_root_ui() -> None:
    for agent_name in _sub_agent_names():
        prompt = _resolve_system_prompt(agent_name)

        assert prompt.startswith("<role>")
        assert "<sub_agent_context>" in prompt
        assert "<sub_agents_overview>" not in prompt
        assert "<ui>" not in prompt


def test_default_prompt_uses_only_global_static_blocks() -> None:
    prompt = _resolve_system_prompt(_DEFAULT_PROMPT_NAME)

    assert "<role>" not in prompt
    assert "<sub_agent_context>" not in prompt
    assert "<sub_agents_overview>" not in prompt
    assert "<ui>" not in prompt


def test_universal_static_protocol_blocks_are_global() -> None:
    """Shared protocol blocks should not copy the full current agent roster."""
    for block_name in ("instructions", "answer_format", "mentions", "citations"):
        reg = prompt_block_registry.get_block(block_name)
        assert reg is not None
        assert reg.agents == []


def test_question_capable_agents_receive_ask_policy_block() -> None:
    """Agents that can ask the user must receive the prompt policy limiting when to ask."""
    reg = prompt_block_registry.get_block("instructions")

    assert reg is not None
    assert reg.content is not None
    assert "Only ask clarifying questions when a required parameter truly cannot be inferred" in reg.content

    missing_agents = sorted(set(_QUESTION_AGENT_NAMES) - set(_registered_agent_names()))
    assert not missing_agents, f"Question-capable agent(s) are not registered: {', '.join(missing_agents)}"

    for agent_name in _QUESTION_AGENT_NAMES:
        block_names = {
            block.name for block in prompt_block_registry.list(agent_name, role=_role(agent_name), block_type="static")
        }
        assert "instructions" in block_names


def test_sub_agent_context_targets_registered_sub_agent_implementations() -> None:
    """A new SubAgent should not miss the worker-context prompt by accident."""
    reg = prompt_block_registry.get_block("sub_agent_context")

    assert reg is not None
    assert reg.agents == []
    assert reg.roles == [ExecutionType.SUB_AGENT.value]


def test_sub_agent_overview_targets_root_role() -> None:
    """Parent-side delegation policy follows the root-role, not MainAgent by name."""
    reg = prompt_block_registry.get_block("sub_agents_overview")

    assert reg is not None
    assert reg.agents == []
    assert reg.roles == [ExecutionType.AGENT.value]
    assert reg.content is not None
    assert "domain fan-out" in reg.content
    assert "cross-source verification" in reg.content


def test_core_sub_agent_descriptions_expose_delegation_triggers() -> None:
    configs = {
        name: implementation._agent_config  # noqa: SLF001
        for name, implementation in AgentFactory.list_implementations().items()
        if name
        in {
            "DefaultSubAgent",
            "EmailsAgent",
            "MeetingsAgent",
            "RecordsAgent",
            "ResearchAgent",
            "SlackAgent",
            "SnowflakeAgent",
            "TasksAgent",
        }
    }

    assert "more than two searches" in configs["ResearchAgent"].description
    assert (
        "Use direct meeting tools only for a single bounded lookup you can answer immediately"
        in configs["MeetingsAgent"].description
    )
    assert "Use direct email tools only for one bounded lookup" in configs["EmailsAgent"].description
    assert "Use direct task tools only for one bounded lookup" in configs["TasksAgent"].description
    assert "Use direct Slack tools only for one bounded lookup" in configs["SlackAgent"].description
    assert "Use direct record tools only for one bounded lookup" in configs["RecordsAgent"].description
    assert "Prefer SnowflakeAgent for analytical aggregations" in configs["RecordsAgent"].description
    assert "Delegate analytical warehouse questions" in configs["SnowflakeAgent"].description
    assert "Prefer specialized sub-agents for domain work" in configs["DefaultSubAgent"].description


def test_throwaway_registered_sub_agent_gets_context_and_parent_message_tool() -> None:
    from framework.decorators import sub_agent
    from framework.registry import tool_registry
    from tools.internal import background_sub_agents  # noqa: F401

    @sub_agent(name="RoleTargetProbeAgent", parents=[MAIN_AGENT_NAME])
    class RoleTargetProbeAgent(SubAgent):
        """Temporary sub-agent used to prove role-based prompt/tool targeting."""

    original_implementations = AgentFactory.list_implementations()
    try:
        AgentFactory.register_implementation("RoleTargetProbeAgent", RoleTargetProbeAgent)

        prompt = build_prompt(agent_name="RoleTargetProbeAgent", role=ExecutionType.SUB_AGENT).prompt
        tools = {
            tool.name
            for tool in tool_registry.get_code_tools_for_agent(
                "RoleTargetProbeAgent",
                agent_role=ExecutionType.SUB_AGENT,
            )
        }
    finally:
        AgentFactory.clear_registrations()
        for name, implementation in original_implementations.items():
            AgentFactory.register_implementation(name, implementation)

    assert "<sub_agent_context>" in prompt
    assert "message_parent" in tools


def test_db_created_sub_role_gets_context_and_parent_message_tool() -> None:
    from framework.agents.sub_agent import SubAgent as RuntimeSubAgent
    from framework.models.agent_models import AgentConfig
    from tools.internal import background_sub_agents  # noqa: F401

    agent = RuntimeSubAgent(
        config=AgentConfig(
            name="TenantBuiltSubAgent",
            description="Tenant-created background worker",
            is_system_agent=False,
        )
    )
    tools = {tool.name for tool in agent.get_tools()}

    assert "<sub_agent_context>" in agent.system_prompt
    assert "message_parent" in tools
