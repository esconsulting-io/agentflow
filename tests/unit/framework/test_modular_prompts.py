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
    list_prompt_blocks,
    validate_prompt_configuration,
)
from framework.prompts.models import PromptResult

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

    def test_action_guidance_block_registered_and_used_for_main_agent(self):
        """Regression: action_guidance must be imported and render in MainAgent's prompt.

        action_guidance is listed in AGENT_BLOCKS["MainAgent"] but previously was not
        imported by framework/prompts/blocks/__init__.py (capabilities/__init__.py was
        the only importer, and nothing imported that package). The block silently
        dropped from the rendered prompt.
        """
        from framework.prompts.block_registry import prompt_block_registry

        # Registered in the registry
        reg = prompt_block_registry.get_block("action_guidance")
        assert reg is not None, "action_guidance block must be registered at import time"
        assert reg.content, "action_guidance content must be non-empty"

        # In MainAgent's block list
        assert "action_guidance" in get_agent_blocks("MainAgent")

        # Rendered in the final prompt
        result = build_prompt(agent_name="MainAgent")
        assert "action_guidance" in result.blocks_used
        assert "Drafting vs. Sending" in result.prompt


class TestPromptBuilder:
    """Test the PromptBuilder class."""

    def test_build_with_disabled_block(self):
        """Disabled blocks are excluded from build output."""
        builder = PromptBuilder("test_agent")
        if "role" in builder.blocks:
            builder.blocks["role"].enabled = False
        result = builder.build()
        assert isinstance(result, PromptResult)
        assert result.token_count > 0
        assert "role" not in result.blocks_used

    def test_init_sorts_blocks_canonically_even_if_registry_returns_unsorted(self, monkeypatch):
        # PromptBuilder's render order = ``self.blocks`` iteration order =
        # the provider prompt-cache key. The builder used to rely on
        # ``get_agent_blocks`` sorting upstream; that's a silent contract.
        # Patch the helper to return reverse order and confirm the
        # builder still lands in canonical order.
        from framework.prompts import agent_blocks

        real = agent_blocks.get_agent_blocks
        monkeypatch.setattr(
            "framework.prompts.builder.prompt_builder.get_agent_blocks",
            lambda name: list(reversed(real(name))),
        )
        builder = PromptBuilder("MainAgent")
        got = list(builder.blocks.keys())
        expected = real("MainAgent")
        assert got == expected, (
            "_load_default_blocks must re-sort so caller order into "
            "get_agent_blocks doesn't leak into the cache-bearing "
            "self.blocks sequence"
        )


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

    def test_build_prompt_preview_renders_in_canonical_order(self):
        # ``block_ids`` is a SET of enabled blocks. Render order is driven
        # by the folder's ``NN-name`` numeric prefix (see
        # framework/prompts/discovery.py), so caller input order must not
        # affect the rendered prompt — otherwise two tenants that persist
        # the same selection in different orders would each blow their own
        # prompt cache without any real configuration difference.
        preview_a = build_prompt_preview(
            agent_name="MainAgent",
            block_ids=["communication", "role"],
        )
        preview_b = build_prompt_preview(
            agent_name="MainAgent",
            block_ids=["role", "communication"],
        )

        # ``20-role/`` is ordered before ``40-communication/`` on disk, so
        # that's the render order regardless of caller input.
        assert preview_a["preview"].index("<role>") < preview_a["preview"].index("<communication>")
        assert preview_a["preview"] == preview_b["preview"]
        assert preview_a["blocks_used"] == preview_b["blocks_used"]

    def test_get_block_details_returns_prompt_block_shape(self):
        details = get_block_details("role", "MainAgent")

        assert details is not None
        assert details["block_type"] == "static"
        assert "description" in details
        assert len(details["description"]) > 0  # Descriptions are now populated

    def test_list_prompt_blocks_without_agent_returns_agent_specific_blocks(self):
        blocks = list_prompt_blocks()

        assert any(block.id == "action_guidance" for block in blocks)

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
