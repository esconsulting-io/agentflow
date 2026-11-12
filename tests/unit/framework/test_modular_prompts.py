"""
Tests for the modular prompt system.
"""

import pytest

from framework.models.enums import ExecutionType
from framework.prompts import build_prompt, get_agent_blocks
from framework.prompts.agent_blocks import get_agent_blocks_with_overrides
from framework.prompts.block_registry import PromptBlockRegistration
from framework.prompts.builder import PromptBuilder
from tests.fixtures.prompt_blocks import prompt_block_row
from tests.utils.tool_defaults import code_tools_for_agent

pytestmark = [pytest.mark.mock_only, pytest.mark.smoke, pytest.mark.unit]


class TestBuildPrompt:
    """Test the build_prompt function."""

    def test_build_with_overrides(self):
        """Test building with a specific block selection."""
        result = build_prompt(blocks=["role", "communication"])

        assert "role" in result.blocks_used
        assert "communication" in result.blocks_used

    def test_action_guidance_block_registered_and_used_for_main_agent(self):
        """Regression: action_guidance must be imported and render in MainAgent's prompt.

        Static prompt discovery must run before prompt rendering. A previous
        import path left this block out of the registry, silently dropping it
        from the rendered prompt.
        """
        from framework.prompts.block_registry import prompt_block_registry

        # Registered in the registry
        reg = prompt_block_registry.get_block("action_guidance")
        assert reg is not None, "action_guidance block must be registered at import time"
        assert reg.content, "action_guidance content must be non-empty"

        # In MainAgent's block list
        assert "action_guidance" in get_agent_blocks("MainAgent", role=ExecutionType.AGENT)

        # Rendered in the final prompt
        result = build_prompt(agent_name="MainAgent", role=ExecutionType.AGENT)
        assert "action_guidance" in result.blocks_used
        assert "<action_guidance>" in result.prompt

    def test_ask_policy_renders_for_agents_with_ask_question(self):
        """The shared ask/proceed policy must reach every agent that can pause for user input."""
        from agents import register_agent_implementations
        from framework.agents.agent_factory import AgentFactory
        from framework.agents.sub_agent import SubAgent
        from tools.internal import ask_question as ask_question_module

        register_agent_implementations()
        ask_question_tool_name = ask_question_module.ask_question.get().name
        from agents.tool_defaults import SYSTEM_AGENT_TOOL_DEFAULTS

        explicit_agent_names = {
            agent_name for agent_name, tools in SYSTEM_AGENT_TOOL_DEFAULTS.items() if ask_question_tool_name in tools
        }
        registered_implementations = AgentFactory.list_implementations()
        missing_agents = sorted(explicit_agent_names - set(registered_implementations))
        assert not missing_agents, f"Question-capable agent(s) are not registered: {', '.join(missing_agents)}"

        question_agent_names = {
            agent_name
            for agent_name, implementation in registered_implementations.items()
            if any(tool.name == ask_question_tool_name for tool in code_tools_for_agent(agent_name))
        }
        assert explicit_agent_names <= question_agent_names

        for agent_name in sorted(question_agent_names):
            implementation = registered_implementations[agent_name]
            role = ExecutionType.SUB_AGENT if issubclass(implementation, SubAgent) else ExecutionType.AGENT
            result = build_prompt(agent_name=agent_name, role=role)

            assert "execution_protocol" in result.blocks_used


class TestPromptBuilder:
    """Test the PromptBuilder class."""

    def test_init_sorts_blocks_canonically_even_if_registry_returns_unsorted(self, monkeypatch):
        # PromptBuilder's render order (``self.blocks`` iteration order) is the
        # provider prompt-cache key, so it must not depend on the order
        # ``get_agent_blocks`` returns.
        from framework.prompts import agent_blocks

        real = agent_blocks.get_agent_blocks
        monkeypatch.setattr(
            "framework.prompts.builder.prompt_builder.get_agent_blocks",
            lambda name, **kwargs: list(reversed(real(name, **kwargs))),
        )
        builder = PromptBuilder("MainAgent", role=ExecutionType.AGENT)
        got = list(builder.blocks.keys())
        expected = real("MainAgent", role=ExecutionType.AGENT)
        assert got == expected, (
            "PromptBuilder must sort so get_agent_blocks order doesn't leak into the cache-bearing self.blocks sequence"
        )

    def test_set_selected_blocks_rejects_unknown_static_ids(self):
        builder = PromptBuilder("MainAgent", role=ExecutionType.AGENT)

        with pytest.raises(ValueError, match="Unknown static prompt block ids"):
            builder.set_selected_blocks(["role", "renamed_static_block"])

    def test_set_selected_blocks_preserves_explicit_caller_order(self):
        builder = PromptBuilder("MainAgent", role=ExecutionType.AGENT)
        selected = list(reversed(list(builder.blocks)[:3]))

        builder.set_selected_blocks(selected)

        assert list(builder.blocks) == selected
        assert list(builder.build().blocks_used) == selected


class TestAgentBlocks:
    """Default static block selection with tenant overrides."""

    def test_agent_blocks_with_overrides_honors_static_targeting_and_order(self, monkeypatch):
        from framework.prompts import agent_blocks as agent_blocks_module

        regs = [
            PromptBlockRegistration(
                name="base_role",
                content="role",
                agents=["TestAgent"],
                order=20,
            ),
            PromptBlockRegistration(
                name="retargeted_role",
                content="retargeted",
                agents=["OtherAgent"],
                order=40,
            ),
        ]
        monkeypatch.setattr(agent_blocks_module.prompt_block_registry, "list", lambda *_args, **_kwargs: regs)

        blocks = get_agent_blocks_with_overrides(
            "TestAgent",
            prompt_block_overrides={
                "base_role": prompt_block_row("base_role", available=False),
                "retargeted_role": prompt_block_row("retargeted_role", agents=["TestAgent"], order=10),
            },
        )

        assert blocks == ["retargeted_role"]
