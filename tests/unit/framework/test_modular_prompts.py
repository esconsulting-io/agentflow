"""
Tests for the modular prompt system.
"""

import pytest

from framework.prompts import build_prompt, get_agent_blocks
from framework.prompts.builder import (
    Prompt,
    PromptBuilder,
    build_prompt_preview,
    get_block_details,
    validate_prompt_configuration,
)
from framework.prompts.models import PromptResult, UserContext

pytestmark = [pytest.mark.mock_only, pytest.mark.smoke, pytest.mark.unit]


class TestBuildPrompt:
    """Test the build_prompt function."""

    def test_build_with_defaults(self):
        """Test building with default blocks for a known agent."""
        result = build_prompt(agent_name="MainAgent")

        assert isinstance(result, PromptResult)
        assert result.prompt
        assert len(result.blocks_used) > 0
        assert result.token_count > 0

    def test_build_with_overrides(self):
        """Test building with specific blocks and custom instructions."""
        result = build_prompt(
            blocks=["role", "communication"],
            custom_instructions="Be helpful and concise.",
        )

        assert "role" in result.blocks_used
        assert "communication" in result.blocks_used
        assert "custom_instructions" in result.blocks_used
        assert "Be helpful and concise" in result.prompt

    def test_unknown_agent_falls_back_to_default(self):
        """Unknown agent names fall back to default block set."""
        blocks = get_agent_blocks("UnknownAgent")
        default_blocks = get_agent_blocks("default")
        assert blocks == default_blocks


class TestPromptBuilder:
    """Test the PromptBuilder class."""

    def test_add_remove_blocks_and_build(self):
        """Test adding/removing blocks and building a prompt."""
        builder = PromptBuilder("test_agent")
        initial_count = len(builder.blocks)

        builder.add_block("test_block", "Test Block", "core", content="Test content")
        assert len(builder.blocks) == initial_count + 1

        builder.remove_block("test_block")
        assert len(builder.blocks) == initial_count

        # Build with a disabled block
        if "role" in builder.blocks:
            builder.blocks["role"].enabled = False
        result = builder.build()
        assert isinstance(result, PromptResult)
        assert result.token_count > 0
        assert "role" not in result.blocks_used

    def test_context_injection(self):
        """Test adding context data."""
        builder = PromptBuilder("test_agent")
        user_context = UserContext(name="John", title="CSM", use_case="Testing")

        builder.add_context("user", user_context)
        assert "user" in builder.context_data


class TestPromptValidation:
    """Test prompt validation and preview APIs."""

    def test_validate_empty_blocks_rejected(self):
        """Empty block list is invalid."""
        result = validate_prompt_configuration("test_agent", {"block_ids": []})
        assert result["valid"] is False
        assert len(result["errors"]) > 0

    def test_build_prompt_preview(self):
        """Preview returns expected structure."""
        preview = build_prompt_preview(
            agent_name="test_agent",
            block_ids=["role", "communication"],
            custom_instructions="Test",
        )

        assert "preview" in preview
        assert "blocks_used" in preview
        assert "estimated_tokens" in preview

    def test_build_prompt_preview_preserves_requested_order(self):
        preview = build_prompt_preview(
            agent_name="MainAgent",
            block_ids=["communication", "role"],
        )

        assert preview["blocks_used"][:2] == ["communication", "role"]
        assert preview["preview"].index("<communication>") < preview["preview"].index("<role>")

    def test_get_block_details_returns_prompt_block_shape(self):
        details = get_block_details("role", "MainAgent")

        assert details is not None
        assert details["block_type"] == "static"
        assert details["type"] == "static"
        assert "description" in details
        assert "tags" in details

    def test_decorator_role_requires_role_block(self):
        from framework.decorators._prompt_assembly import build_system_prompt_from_decorator

        with pytest.raises(ValueError, match="role="):
            build_system_prompt_from_decorator(
                agent_name="MainAgent",
                system_prompt=None,
                role="Custom role",
                blocks=["communication"],
                block_overrides=None,
            )


class TestTinyPrompt:
    def test_add_blocks_with_renderer_preserves_order(self):
        p = Prompt()

        def render(block_id: str) -> str:
            return f"content:{block_id}"

        p.add_blocks(["a", "b", "c"], render=render)
        out = p.render()

        assert out.index("<a>") < out.index("<b>") < out.index("<c>")
        assert "<a>\ncontent:a\n</a>" in out


if __name__ == "__main__":
    pytest.main([__file__])
