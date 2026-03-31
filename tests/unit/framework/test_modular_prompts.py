"""
Tests for the modular prompt system.
"""

import pytest

pytestmark = [pytest.mark.mock_only, pytest.mark.smoke, pytest.mark.unit]

from framework.prompts import build_prompt, get_agent_blocks
from framework.prompts.builder import (
    Prompt,
    PromptBuilder,
    build_prompt_preview,
    list_prompt_blocks,
    validate_prompt_configuration,
)
from framework.prompts.models import PromptResult, UserContext


class TestBuildPrompt:
    """Test the build_prompt function."""

    def test_build_with_defaults(self):
        """Test building with default blocks."""
        result = build_prompt(agent_name="MainAgent")

        assert isinstance(result, PromptResult)
        assert result.prompt
        assert len(result.blocks_used) > 0
        assert result.token_count > 0

    def test_build_with_specific_blocks(self):
        """Test building with specific blocks."""
        result = build_prompt(blocks=["role", "communication"])

        assert "role" in result.blocks_used
        assert "communication" in result.blocks_used

    def test_build_with_custom_instructions(self):
        """Test building with custom instructions."""
        result = build_prompt(
            blocks=["role"],
            custom_instructions="Be helpful and concise.",
        )

        assert "custom_instructions" in result.blocks_used
        assert "Be helpful and concise" in result.prompt

    def test_main_agent_prompt_prefers_scheduled_task_artifact_for_future_followups(self):
        """Scheduled follow-up asks should steer to the scheduled-task artifact, not task draft."""
        result = build_prompt(agent_name="MainAgent", include_datetime=False)

        scheduled_task_phrase = (
            "Use `<draft_scheduled_task>` instead of `<draft_task>` whenever the request "
            "is for a future conversation follow-up, a specific future run time, or a recurring cadence."
        )
        task_phrase = (
            "Do not use `<draft_task>` when the request is for the agent to wake this "
            "conversation later, follow up at a specific time, or run on a recurring cadence; "
            "use `<draft_scheduled_task>` instead."
        )

        assert scheduled_task_phrase in result.prompt
        assert task_phrase in result.prompt
        assert result.prompt.index("**Scheduled Task Draft:**") < result.prompt.index("**Task Draft:**")


class TestPromptBuilder:
    """Test the PromptBuilder class."""

    def test_initialization(self):
        """Test builder initialization."""
        builder = PromptBuilder("test_agent")

        assert builder.agent_name == "test_agent"
        assert len(builder.blocks) > 0
        assert builder.include_datetime is True

    def test_add_remove_blocks(self):
        """Test adding and removing blocks."""
        builder = PromptBuilder("test_agent")
        initial_count = len(builder.blocks)

        builder.add_block("test_block", "Test Block", "core", content="Test content")
        assert len(builder.blocks) == initial_count + 1

        builder.remove_block("test_block")
        assert len(builder.blocks) == initial_count

    def test_context_injection(self):
        """Test adding context data."""
        builder = PromptBuilder("test_agent")
        user_context = UserContext(name="John", title="CSM", use_case="Testing")

        builder.add_context("user", user_context)
        assert "user" in builder.context_data

    def test_build(self):
        """Test building a prompt."""
        builder = PromptBuilder("test_agent")
        result = builder.build()

        assert isinstance(result, PromptResult)
        assert result.prompt
        assert result.token_count > 0

    def test_block_enable_disable(self):
        """Test enabling and disabling blocks."""
        builder = PromptBuilder("test_agent")

        if "role" in builder.blocks:
            builder.blocks["role"].enabled = False
        result = builder.build()

        assert "role" not in result.blocks_used


class TestRegistry:
    """Test the registry functions."""

    def test_get_agent_blocks(self):
        """Test getting agent blocks."""
        blocks = get_agent_blocks("MainAgent")

        assert isinstance(blocks, list)
        assert len(blocks) > 0
        assert "role" in blocks

    def test_unknown_agent_fallback(self):
        """Test fallback for unknown agent."""
        blocks = get_agent_blocks("UnknownAgent")
        default_blocks = get_agent_blocks("default")

        assert blocks == default_blocks


class TestAPIFunctions:
    """Test the API functions."""

    def test_list_prompt_blocks(self):
        """Test listing prompt blocks."""
        blocks = list_prompt_blocks("MainAgent")

        assert isinstance(blocks, list)
        assert len(blocks) > 0
        assert hasattr(blocks[0], "id")
        assert hasattr(blocks[0], "name")

    def test_build_prompt_preview(self):
        """Test building a prompt preview."""
        preview = build_prompt_preview(
            agent_name="test_agent",
            selected_blocks=["role", "communication"],
            include_datetime=True,
            custom_instructions="Test",
        )

        assert "preview" in preview
        assert "blocks_used" in preview
        assert "estimated_tokens" in preview

    def test_validate_configuration(self):
        """Test prompt configuration validation."""
        result = validate_prompt_configuration("test_agent", {"selected_blocks": ["role"]})

        assert "valid" in result
        assert "errors" in result
        assert "warnings" in result

    def test_validate_empty_blocks(self):
        """Test validation with empty blocks."""
        result = validate_prompt_configuration("test_agent", {"selected_blocks": []})

        assert result["valid"] is False
        assert len(result["errors"]) > 0


class TestErrorHandling:
    """Test error handling."""

    def test_missing_generator(self):
        """Test handling of missing generator functions."""
        builder = PromptBuilder("test_agent")
        builder.add_block("bad_block", "Bad", "core", generator="nonexistent")
        result = builder.build()
        assert "bad_block" not in result.blocks_used

    def test_invalid_block_content(self):
        """Test handling of invalid block content."""
        builder = PromptBuilder("test_agent")
        builder.add_block("empty_block", "Empty", "core", content=None)
        result = builder.build()
        assert isinstance(result, PromptResult)


class TestTinyPrompt:
    def test_add_blocks_with_renderer_preserves_order(self):
        p = Prompt()

        def render(block_id: str) -> str:
            return f"content:{block_id}"

        p.add_blocks(["a", "b", "c"], render=render)
        out = p.render()

        assert out.index("<a>") < out.index("<b>") < out.index("<c>")
        assert "<a>\ncontent:a\n</a>" in out
        assert "<b>\ncontent:b\n</b>" in out
        assert "<c>\ncontent:c\n</c>" in out

    def test_add_blocks_with_tuples(self):
        p = Prompt()
        p.add_blocks([("x", "X"), ("y", "Y")])
        out = p.render()
        assert "<x>\nX\n</x>" in out
        assert "<y>\nY\n</y>" in out


class TestKnowledgeBasesBlock:
    def test_build_prompt_produces_valid_result(self):
        result = build_prompt(agent_name="MainAgent", include_datetime=False)
        # knowledge_bases block is async and only included when KBs exist.
        # Verify the prompt builds successfully with core blocks present.
        assert "role" in result.blocks_used
        assert result.prompt  # Non-empty prompt


if __name__ == "__main__":
    pytest.main([__file__])
