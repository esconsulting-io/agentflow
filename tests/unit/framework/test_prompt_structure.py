"""Structural prompt rendering tests.

These tests protect prompt wiring without snapshotting the prose of every
agent's rendered system prompt.
"""

from __future__ import annotations

import pytest

from agents import register_agent_implementations
from config.settings import MAIN_AGENT_NAME, SUB_AGENT_NAMES
from framework.agents.agent_factory import AgentFactory
from framework.agents.sub_agent import SubAgent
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


def _resolve_system_prompt(agent_name: str) -> str:
    """Mirror ``PromptMixin.system_prompt``'s decorator-aware resolution."""
    impl = AgentFactory.list_implementations().get(agent_name)
    config = getattr(impl, "_agent_config", None) if impl is not None else None
    decorated = getattr(config, "system_prompt", None)
    if isinstance(decorated, str) and decorated:
        return decorated
    return build_prompt(agent_name=agent_name).prompt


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


def test_background_dispatchable_sub_agents_are_registered() -> None:
    missing = sorted(set(SUB_AGENT_NAMES) - set(_registered_agent_names()))
    assert not missing, f"Unregistered background sub-agent(s): {', '.join(missing)}"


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
        block_names = {block.name for block in prompt_block_registry.list(agent_name, block_type="static")}
        assert "instructions" in block_names


def test_sub_agent_context_targets_registered_sub_agent_implementations() -> None:
    """A new SubAgent should not miss the worker-context prompt by accident."""
    reg = prompt_block_registry.get_block("sub_agent_context")

    assert reg is not None
    assert sorted(reg.agents) == _sub_agent_names()
