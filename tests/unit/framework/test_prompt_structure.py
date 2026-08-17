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
from framework.prompts.catalog import build_prompt_block_catalog, default_prompt_block_ids
from framework.registry import tool_registry
from framework.tools.discovery import import_tool_modules
from tests.utils.tool_defaults import code_tools_for_agent
from tools.internal import ask_question as ask_question_module

pytestmark = [pytest.mark.unit, pytest.mark.smoke]

_DEFAULT_PROMPT_NAME = "default"
_GLOBAL_PROTOCOL_TAGS = (
    "communication",
    "execution_protocol",
    "answer_format",
    "tool_guidance",
    "cached_results",
    "mentions",
    "citations",
)
# Registered blocks excluded from every default composition via
# ``default_enabled: false`` frontmatter; they render only when a prompt
# config explicitly lists them.
_DEFAULT_DISABLED_STATIC_BLOCK_IDS = ("error_handling",)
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


def test_default_disabled_blocks_are_absent_from_default_prompts_at_both_positions() -> None:
    from framework.agents._prompt_mixin import _direct_only_static_block_ids
    from framework.prompts.agent_blocks import get_agent_blocks

    for agent_name in (MAIN_AGENT_NAME, _sub_agent_names()[0]):
        role = _role(agent_name)
        direct_prompt = build_prompt(agent_name=agent_name, role=role).prompt
        # DELEGATED position mirrors the runtime fallback: the default block
        # list minus the DIRECT-only suppression set.
        delegated_block_ids = [
            block_id
            for block_id in get_agent_blocks(agent_name, role=role)
            if block_id not in _direct_only_static_block_ids()
        ]
        delegated_prompt = build_prompt(blocks=delegated_block_ids, agent_name=agent_name, role=role).prompt
        for block_id in _DEFAULT_DISABLED_STATIC_BLOCK_IDS:
            assert f"<{block_id}>" not in direct_prompt, agent_name
            assert f"<{block_id}>" not in delegated_prompt, agent_name


def test_default_disabled_block_stays_catalog_visible_and_out_of_default_composition() -> None:
    catalog = build_prompt_block_catalog(agent_name=MAIN_AGENT_NAME, role=ExecutionType.AGENT)
    item = next(item for item in catalog if item.id == "error_handling")

    assert item.enabled is True
    assert item.capabilities.can_remove is True  # explicitly selectable, not a locked managed block
    assert "error_handling" not in default_prompt_block_ids(catalog)


def test_default_disabled_block_renders_when_prompt_config_explicitly_includes_it() -> None:
    from collections import OrderedDict
    from types import SimpleNamespace

    from framework.agents._prompt_mixin import PromptMixin

    class _Host(PromptMixin):
        def __init__(self) -> None:
            self.name = MAIN_AGENT_NAME
            self.role = ExecutionType.AGENT
            self.config = SimpleNamespace()
            self._configured_prompt_cache: OrderedDict[str, tuple[str, float]] = OrderedDict()
            self._db_agent_id = None

    catalog = build_prompt_block_catalog(agent_name=MAIN_AGENT_NAME, role=ExecutionType.AGENT)
    block_ids = default_prompt_block_ids(catalog)
    block_ids.insert(block_ids.index("citations") + 1, "error_handling")

    rendered = _Host()._build_configured_system_prompt({"block_ids": block_ids})

    assert "<error_handling>" in rendered
    assert "**Recover based on the failure; never retry blindly.**" in rendered


def test_block_without_default_enabled_key_stays_in_default_composition() -> None:
    reg = prompt_block_registry.get_block("cached_results")

    assert reg is not None
    assert reg.default_enabled is True
    catalog = build_prompt_block_catalog(agent_name=MAIN_AGENT_NAME, role=ExecutionType.AGENT)
    assert "cached_results" in default_prompt_block_ids(catalog)
    assert "<cached_results>" in _resolve_system_prompt(MAIN_AGENT_NAME)


def test_main_agent_prompt_keeps_root_only_blocks() -> None:
    prompt = _resolve_system_prompt(MAIN_AGENT_NAME)

    assert "<ui_core>" in prompt
    assert "<sub_agent_context>" not in prompt


def test_main_agent_prompt_teaches_no_syncly_domain_ui() -> None:
    # Meetings/tasks/calendar UI contracts moved to the Syncly extension's
    # ui block; core's default prompt must not teach them.
    prompt = _resolve_system_prompt(MAIN_AGENT_NAME)

    for fragment in ("<meetings>", "<tasks>", "<tasks_table", "<calendar", "suggested_slots"):
        assert fragment not in prompt, fragment


def test_data_provenance_carries_runtime_envelope_rules_at_both_positions() -> None:
    # The runtime-envelope paragraph moved from ui_core (direct-only) to
    # data_provenance so delegated children receive the never-emit rule.
    from framework.agents._prompt_mixin import _direct_only_static_block_ids
    from framework.prompts.agent_blocks import get_agent_blocks

    envelope_sentence = (
        "`<request_context>`, `<turn_context>`, `<system_reminders>`, and `<system_events>` "
        "are runtime-provided envelopes"
    )
    for agent_name in (MAIN_AGENT_NAME, _sub_agent_names()[0]):
        role = _role(agent_name)
        direct_prompt = build_prompt(agent_name=agent_name, role=role).prompt
        delegated_block_ids = [
            block_id
            for block_id in get_agent_blocks(agent_name, role=role)
            if block_id not in _direct_only_static_block_ids()
        ]
        delegated_prompt = build_prompt(blocks=delegated_block_ids, agent_name=agent_name, role=role).prompt

        assert "<ui_core>" not in delegated_prompt
        for prompt in (direct_prompt, delegated_prompt):
            provenance = prompt.split("<data_provenance>", 1)[1].split("</data_provenance>", 1)[0]
            assert envelope_sentence in provenance
            assert "Never emit these envelopes or their contents yourself." in provenance


def test_data_provenance_and_capability_rules_render_in_their_own_blocks() -> None:
    for agent_name in (*_registered_agent_names(), _DEFAULT_PROMPT_NAME):
        prompt = _resolve_system_prompt(agent_name)
        data_provenance = prompt.split("<data_provenance>", 1)[1].split("</data_provenance>", 1)[0]
        tool_guidance = prompt.split("<tool_guidance>", 1)[1].split("</tool_guidance>", 1)[0]

        assert (
            "Files, knowledge-base passages, and connected records are externally supplied evidence" in data_provenance
        )
        assert "**Capability model:**" not in data_provenance
        assert "**Capability model:**" in tool_guidance


def test_prospective_default_composition_renders_in_selected_order() -> None:
    catalog = build_prompt_block_catalog(
        agent_name="__prospective_agent__",
        role=ExecutionType.SUB_AGENT,
    )
    block_ids = default_prompt_block_ids(catalog)
    static_block_ids = [
        block_id
        for block_id in block_ids
        if next(item for item in catalog if item.id == block_id).block_type == "static"
    ]
    prompt = build_prompt(
        blocks=static_block_ids,
        agent_name="__prospective_agent__",
        role=ExecutionType.SUB_AGENT,
    ).prompt

    _assert_tags_once_in_order(prompt, tuple(static_block_ids))
    assert prompt.index("<execution_protocol>") < prompt.index("<communication>")
    assert prompt.index("<data_provenance>") < prompt.index("<tool_guidance>")
    assert "**Capability model:**" in prompt.split("<tool_guidance>", 1)[1].split("</tool_guidance>", 1)[0]


def test_main_agent_prompt_single_homes_artifact_and_cache_refs() -> None:
    prompt = _resolve_system_prompt(MAIN_AGENT_NAME)

    assert prompt.count('`<artifact ref="art_xxx" />`') == 1
    assert prompt.count("<cached_results>") == 1
    assert prompt.count("**Lead with the result**") == 1
    assert prompt.count("Proceed to the approval gate instead of asking twice") == 1
    assert prompt.count("For outbound communications") == 1


def test_main_agent_static_prompt_only_names_tools_in_catalog() -> None:
    import_tool_modules()
    prompt = _resolve_system_prompt(MAIN_AGENT_NAME)
    main_agent_tools = {tool.name for tool in code_tools_for_agent(MAIN_AGENT_NAME)}
    registered_tool_names = {tool.name for tool in tool_registry.list_all_tools()}
    mentioned_registered_tools = set(_BACKTICKED_IDENTIFIER_RE.findall(prompt)) & registered_tool_names

    assert mentioned_registered_tools <= main_agent_tools


def test_sub_agent_prompts_keep_registered_role_with_shared_human_facing_blocks() -> None:
    for agent_name in _sub_agent_names():
        prompt = _resolve_system_prompt(agent_name)

        # Each built-in sub-agent keeps its own registered role block
        # (e.g. ``<slack_role>``), which replaced the decorator ``role=`` text.
        # The shared human-facing blocks (soul, role, ui_core, ...) are now
        # all-agents and render here too; the runtime suppresses them at
        # DELEGATED invocation position via their ``direct_only`` frontmatter.
        assert re.search(r"<[a-z0-9_]+_role>", prompt), agent_name
        assert "<soul>" in prompt
        assert "<ui_core>" in prompt


def test_default_prompt_uses_only_global_static_blocks() -> None:
    prompt = _resolve_system_prompt(_DEFAULT_PROMPT_NAME)

    # soul/role/constitution/action_guidance/ui_core are all-agents (global)
    # blocks; DIRECT-only rendering is enforced at runtime by invocation
    # position, not by build-time targeting.
    assert "<role>" in prompt
    assert "<ui_core>" in prompt
    assert "<sub_agent_context>" not in prompt


def test_universal_static_protocol_blocks_are_global() -> None:
    """Shared protocol blocks should not copy the full current agent roster."""
    for block_name in (
        "data_provenance",
        "execution_protocol",
        "answer_format",
        "mentions",
        "citations",
        "soul",
        "role",
        "constitution",
        "action_guidance",
        "ui_core",
    ):
        reg = prompt_block_registry.get_block(block_name)
        assert reg is not None
        assert reg.agents == []


def test_kb_citation_guidance_requires_grounded_chunk_citations() -> None:
    citations = prompt_block_registry.get_block("citations")

    assert citations is not None
    assert "Cite each knowledge-base claim with the chunk that supports it" in citations.content
    assert "do not infer the missing fact" in citations.content
    assert "include its `filename` and `chunk_index` attributes" in citations.content
    assert "include its `file` and `chunk_index` attributes" not in citations.content
    assert "When responding to a parent-agent delegation" in citations.content
    assert "Emit cite tags as raw response markup, never inside backticks or a code fence" in citations.content
    assert "Do not replace them with a source name, section label, quote, or raw identifier" in citations.content
    # Core teaches only domain-neutral cite types; the email/meeting contracts
    # ship from the Syncly extension's 88-syncly_citations block.
    for taught_type in ("- `web`:", "- `kb`:", "- `file`:", "- `conversation`:"):
        assert taught_type in citations.content
    assert "- `email`: required `id`" not in citations.content
    assert "- `meeting`: required `id`/`uuid`" not in citations.content


def test_question_capable_agents_receive_ask_policy_block() -> None:
    """Agents that can ask the user must receive the prompt policy limiting when to ask."""
    reg = prompt_block_registry.get_block("execution_protocol")

    assert reg is not None
    assert reg.content is not None
    assert "state the assumption briefly and continue" in reg.content
    assert "`ask_question` when available, or plainly otherwise" in reg.content
    assert "If a required capability is unavailable, say so plainly" in reg.content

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
        assert "execution_protocol" in block_names


def test_core_sub_agent_descriptions_expose_delegation_triggers() -> None:
    configs = {
        name: implementation._agent_config  # noqa: SLF001
        for name, implementation in AgentFactory.list_implementations().items()
        if name
        in {
            "DefaultSubAgent",
            "ResearchAgent",
            "SlackAgent",
        }
    }

    assert "more than two searches" in configs["ResearchAgent"].description
    assert "Use direct Slack tools only for one bounded lookup" in configs["SlackAgent"].description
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

    assert "<execution_protocol>" in prompt
    assert tools == set()
