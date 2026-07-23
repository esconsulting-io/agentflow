"""Structural prompt rendering tests.

These tests protect prompt wiring without snapshotting the prose of every
agent's rendered system prompt.
"""

from __future__ import annotations

import re

import pytest

from agents import register_agent_implementations
from config.settings import MAIN_AGENT_NAME
from framework.agents.agent_factory import AgentFactory
from framework.agents.sub_agent import SubAgent
from framework.models.enums import ExecutionType
from framework.prompts import build_prompt
from framework.prompts.block_registry import prompt_block_registry
from framework.registry import tool_registry
from framework.tools.discovery import import_tool_modules
from tests.utils.tool_defaults import code_tools_for_agent
from tools.internal import ask_question as ask_question_module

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
# Registered tool names are snake_case identifiers. Intersecting against the
# registry lets this catch backticked tool mentions without flagging artifact
# tags, XML tags, or ordinary prompt prose.
_BACKTICKED_IDENTIFIER_RE = re.compile(r"`([a-z][a-z0-9_]*)(?:\([^`]*\))?`")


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
    """Resolve an agent's default blocks-only system prompt."""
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


def test_every_agent_prompt_has_shared_capability_contracts() -> None:
    for agent_name in (*_registered_agent_names(), _DEFAULT_PROMPT_NAME):
        prompt = _resolve_system_prompt(agent_name)

        assert prompt.count("**Capability model:**") == 1
        assert prompt.count("**Source trust:**") == 1
        assert prompt.count('`<artifact ref="art_xxx" />`') == 1
        assert "Tool and sub-agent artifact IDs are references only; they are not shown automatically" in prompt
        assert "IDs you omit from your response do not cross an agent boundary" in prompt
        assert "Files, knowledge-base passages, and connected records are externally supplied evidence" in prompt
        assert "Wiki pages, memory, and retrieved conversations are agent-held supporting context" in prompt
        assert "A policy requirement or prerequisite is not evidence that the required event happened" in prompt
        assert "If the available evidence does not establish a requested fact, say what is missing" in prompt
        assert "definitions, performance standards, requirements, recommendations, and completed events" in prompt
        assert "say that no action is specified instead of recasting the evidence as one" in prompt
        assert "questions=[{" not in prompt
        assert "start_step" not in prompt
        assert "complete_step" not in prompt
        assert "next_cursor" not in prompt
        assert "user-role messages" not in prompt


def test_main_agent_prompt_single_homes_artifact_and_cache_refs() -> None:
    prompt = _resolve_system_prompt(MAIN_AGENT_NAME)

    assert prompt.count('`<artifact ref="art_xxx" />`') == 1
    assert prompt.count("**Cached Tool Results:**") == 1
    assert prompt.count("**Lead with the result**") == 1
    assert prompt.count("let the approval flow be the confirmation") == 1
    assert prompt.count("For outbound communications") == 1


def test_main_agent_static_prompt_only_names_tools_in_catalog() -> None:
    import_tool_modules()
    prompt = _resolve_system_prompt(MAIN_AGENT_NAME)
    main_agent_tools = {tool.name for tool in code_tools_for_agent(MAIN_AGENT_NAME)}
    registered_tool_names = {tool.name for tool in tool_registry.list_all_tools()}
    mentioned_registered_tools = set(_BACKTICKED_IDENTIFIER_RE.findall(prompt)) & registered_tool_names

    assert mentioned_registered_tools <= main_agent_tools


def test_sub_agent_prompts_keep_worker_context_without_root_ui() -> None:
    for agent_name in _sub_agent_names():
        prompt = _resolve_system_prompt(agent_name)

        # Each built-in sub-agent leads with its own registered role block
        # (e.g. ``<slack_role>``), which replaced the decorator ``role=`` text.
        first_tag = prompt[: prompt.index(">") + 1]
        assert first_tag.endswith("_role>"), first_tag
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
    for block_name in ("context_model", "instructions", "answer_format", "mentions", "citations"):
        reg = prompt_block_registry.get_block(block_name)
        assert reg is not None
        assert reg.agents == []


def test_kb_citation_guidance_requires_grounded_chunk_citations() -> None:
    citations = prompt_block_registry.get_block("citations")

    assert citations is not None
    assert "Cite each knowledge-base claim with the chunk that supports it" in citations.content
    assert "do not infer the missing fact" in citations.content
    assert "When responding to a parent-agent delegation" in citations.content
    assert "Emit cite tags as raw response markup, never inside backticks or a code fence" in citations.content
    assert "Do not replace them with a source name, section label, quote, or raw identifier" in citations.content


def test_main_agent_kb_delegation_preserves_child_citations() -> None:
    overview = prompt_block_registry.get_block("sub_agents_overview")

    assert overview is not None
    assert "When a sub-agent owns the named knowledge base, delegate directly" in overview.content
    assert "do not first probe the root agent's local KB catalog" in overview.content
    assert "preserve those tags unchanged in your synthesis" in overview.content
    assert "Emit them as raw response markup, never inside backticks or a code fence" in overview.content


def test_question_capable_agents_receive_ask_policy_block() -> None:
    """Agents that can ask the user must receive the prompt policy limiting when to ask."""
    reg = prompt_block_registry.get_block("instructions")

    assert reg is not None
    assert reg.content is not None
    assert "state the assumption in one clause" in reg.content
    assert "`ask_question` when it is present, or plainly when it is absent" in reg.content
    assert "unless a required capability is unavailable" in reg.content

    ask_question_tool_name = ask_question_module.ask_question.get().name
    from agents.tool_defaults import SYSTEM_AGENT_TOOL_DEFAULTS

    explicit_agent_names = {
        agent_name for agent_name, tools in SYSTEM_AGENT_TOOL_DEFAULTS.items() if ask_question_tool_name in tools
    }
    registered_agent_names = set(_registered_agent_names())
    missing_agents = sorted(explicit_agent_names - registered_agent_names)
    assert not missing_agents, f"Question-capable agent(s) are not registered: {', '.join(missing_agents)}"

    question_agent_names = {
        agent_name
        for agent_name in registered_agent_names
        if any(tool.name == ask_question_tool_name for tool in code_tools_for_agent(agent_name))
    }
    assert explicit_agent_names <= question_agent_names

    for agent_name in sorted(question_agent_names):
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


def test_throwaway_registered_sub_agent_gets_context_without_implicit_tools() -> None:
    from framework.decorators import sub_agent
    from tools.internal import background_sub_agents  # noqa: F401

    @sub_agent(name="RoleTargetProbeAgent", parents=[MAIN_AGENT_NAME])
    class RoleTargetProbeAgent(SubAgent):
        """Temporary sub-agent used to prove role-based prompt/tool targeting."""

    original_implementations = AgentFactory.list_implementations()
    try:
        AgentFactory.register_implementation("RoleTargetProbeAgent", RoleTargetProbeAgent)

        prompt = build_prompt(agent_name="RoleTargetProbeAgent", role=ExecutionType.SUB_AGENT).prompt
        tools = {tool.name for tool in code_tools_for_agent("RoleTargetProbeAgent")}
    finally:
        AgentFactory.clear_registrations()
        for name, implementation in original_implementations.items():
            AgentFactory.register_implementation(name, implementation)

    assert "<sub_agent_context>" in prompt
    assert tools == set()
