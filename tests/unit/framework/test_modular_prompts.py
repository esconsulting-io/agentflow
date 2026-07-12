"""
Tests for the modular prompt system.
"""

import pytest

from framework.models.enums import ExecutionType
from framework.prompts import build_prompt, get_agent_blocks
from framework.prompts.agent_blocks import get_agent_blocks_with_overrides
from framework.prompts.block_registry import PromptBlockRegistration
from framework.prompts.builder import (
    PromptBuilder,
    build_prompt_preview,
    get_block_details,
    list_prompt_blocks,
    validate_prompt_configuration,
)
from framework.prompts.configuration import CUSTOM_INSTRUCTIONS_BLOCK_ID
from framework.prompts.errors import PromptBlockContractError
from framework.prompts.models import PromptResult
from framework.registry import tool_registry

pytestmark = [pytest.mark.mock_only, pytest.mark.smoke, pytest.mark.unit]

ASK_POLICY_HEADING = "Proceed under stated assumptions; ask only when blocked"
ASK_ASSUMPTION_EXAMPLE = "Assuming you mean the Q3 pipeline"
ASK_POLICY_REQUIRED_PHRASES = (
    ASK_POLICY_HEADING,
    "state the assumption in one clause",
    "hard to reverse and materially ambiguous",
    "required access or credentials are missing",
    "genuinely underdetermined",
    "Never ask to offload a judgment call you can make",
)
ASK_POLICY_TOOL_GUIDANCE_BANNED_PHRASES = (
    "critical information",
    "Use `ask_question` sparingly",
)
ASK_POLICY_ERROR_HANDLING_BANNED_PHRASES = ("ask the user for clarification",)


class TestBuildPrompt:
    """Test the build_prompt function."""

    def test_build_with_defaults(self):
        """Test building with default blocks for a known agent."""
        result = build_prompt(agent_name="MainAgent", role=ExecutionType.AGENT)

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

    def test_unknown_agent_without_role_is_rejected(self):
        """Role-targeted prompt lookup requires the caller to provide runtime role."""
        with pytest.raises(PromptBlockContractError, match="role is required"):
            get_agent_blocks("UnknownAgent")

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
        assert "Drafting vs. Sending" in result.prompt

    def test_ask_policy_renders_for_agents_with_ask_question(self):
        """The shared ask/proceed policy must reach every agent that can pause for user input."""
        from agents import register_agent_implementations
        from framework.agents.agent_factory import AgentFactory
        from framework.agents.sub_agent import SubAgent
        from tools.internal import ask_question as ask_question_module

        register_agent_implementations()
        ask_question_tool_name = ask_question_module.ask_question.get().name
        explicit_agent_names = tool_registry.get_decorator_tool_target_agents(ask_question_tool_name)
        registered_implementations = AgentFactory.list_implementations()
        missing_agents = sorted(explicit_agent_names - set(registered_implementations))
        assert not missing_agents, f"Question-capable agent(s) are not registered: {', '.join(missing_agents)}"

        question_agent_names = {
            agent_name
            for agent_name, implementation in registered_implementations.items()
            if any(
                tool.name == ask_question_tool_name
                for tool in tool_registry.get_code_tools_for_agent(
                    agent_name,
                    agent_role=ExecutionType.SUB_AGENT if issubclass(implementation, SubAgent) else ExecutionType.AGENT,
                )
            )
        }
        assert "SnowflakeAgent" in question_agent_names
        assert explicit_agent_names <= question_agent_names

        for agent_name in sorted(question_agent_names):
            implementation = registered_implementations[agent_name]
            role = ExecutionType.SUB_AGENT if issubclass(implementation, SubAgent) else ExecutionType.AGENT
            result = build_prompt(agent_name=agent_name, role=role)

            assert "instructions" in result.blocks_used
            assert ASK_POLICY_HEADING in result.prompt
            assert ASK_ASSUMPTION_EXAMPLE in result.prompt

    def test_ask_policy_has_single_prompt_owner(self):
        """Nearby prompt blocks may reference the policy, but only instructions states the rule."""
        from framework.prompts.block_registry import prompt_block_registry

        owners = [
            reg.name
            for reg in prompt_block_registry.get_all_blocks()
            if reg.block_type == "static" and ASK_POLICY_HEADING in (reg.content or "")
        ]
        assert owners == ["instructions"]

        instructions = prompt_block_registry.get_block("instructions")
        assert instructions is not None
        assert instructions.content is not None
        for phrase in ASK_POLICY_REQUIRED_PHRASES:
            assert phrase in instructions.content

        tool_guidance = prompt_block_registry.get_block("tool_guidance")
        assert tool_guidance is not None
        assert "ask-vs-proceed policy in your instructions" in tool_guidance.content
        assert "only the current tool catalog is authoritative" in tool_guidance.content
        assert "only call `load_skill` for a skill listed in the current `<available_skills>` catalog" in (
            tool_guidance.content
        )
        for phrase in ASK_POLICY_TOOL_GUIDANCE_BANNED_PHRASES:
            assert phrase not in tool_guidance.content

        error_handling = prompt_block_registry.get_block("error_handling")
        assert error_handling is not None
        assert "Ask the user only after alternatives are exhausted" in error_handling.content
        for phrase in ASK_POLICY_ERROR_HANDLING_BANNED_PHRASES:
            assert phrase not in error_handling.content

    @pytest.mark.asyncio
    async def test_async_build_skips_sync_token_estimation(self):
        """Prompt builds inside request handlers must not run tokenization on the event loop."""
        result = build_prompt(agent_name="MainAgent", role=ExecutionType.AGENT)

        assert isinstance(result, PromptResult)
        assert result.prompt
        assert result.token_count is None


class TestPromptBuilder:
    """Test the PromptBuilder class."""

    def test_build_with_disabled_block(self):
        """Disabled blocks are excluded from build output."""
        builder = PromptBuilder("MainAgent", role=ExecutionType.AGENT)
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
            lambda name, **kwargs: list(reversed(real(name, **kwargs))),
        )
        builder = PromptBuilder("MainAgent", role=ExecutionType.AGENT)
        got = list(builder.blocks.keys())
        expected = real("MainAgent", role=ExecutionType.AGENT)
        assert got == expected, (
            "_load_default_blocks must re-sort so caller order into "
            "get_agent_blocks doesn't leak into the cache-bearing "
            "self.blocks sequence"
        )

    def test_set_enabled_blocks_rejects_unknown_static_ids(self):
        builder = PromptBuilder("MainAgent", role=ExecutionType.AGENT)

        with pytest.raises(ValueError, match="Unknown static prompt block ids"):
            builder.set_enabled_blocks(["role", "renamed_static_block"])


class TestPromptValidation:
    """Test prompt validation and preview APIs."""

    def test_validate_empty_static_blocks_allowed(self):
        """Empty static block list is an explicit, valid selection."""
        result = validate_prompt_configuration(
            "MainAgent",
            {"static_block_ids": [], "role": ExecutionType.AGENT},
        )
        assert result["valid"] is True
        assert result["errors"] == []

    def test_validate_rejects_unknown_static_and_context_blocks(self):
        result = validate_prompt_configuration(
            "MainAgent",
            {
                "static_block_ids": ["role", "missing_static"],
                "dynamic_block_ids": ["available_skills", "missing_context"],
                "role": ExecutionType.AGENT,
            },
        )

        assert result["valid"] is False
        assert result["errors"] == [
            "Unknown static prompt blocks: ['missing_static']",
            "Unknown dynamic prompt blocks: ['missing_context']",
        ]

    def test_validate_rejects_malformed_prompt_block_ids(self):
        result = validate_prompt_configuration(
            "MainAgent",
            {
                "static_block_ids": [" role "],
                "dynamic_block_ids": ["available_skills", "available_skills"],
                "role": ExecutionType.AGENT,
            },
        )

        assert result["valid"] is False
        assert result["errors"] == ["static_block_ids at index 0 cannot contain leading or trailing whitespace"]

        result = validate_prompt_configuration(
            "MainAgent",
            {
                "static_block_ids": ["role"],
                "dynamic_block_ids": ["available_skills", "available_skills"],
                "role": ExecutionType.AGENT,
            },
        )

        assert result["valid"] is False
        assert result["errors"] == ["duplicate dynamic_block_ids value 'available_skills'"]

    def test_validate_rejects_blocks_in_wrong_lane(self):
        result = validate_prompt_configuration(
            "MainAgent",
            {
                "static_block_ids": ["available_skills"],
                "dynamic_block_ids": ["role"],
                "role": ExecutionType.AGENT,
            },
        )

        assert result["valid"] is False
        assert result["errors"] == [
            "Unknown static prompt blocks: ['available_skills']",
            "Unknown dynamic prompt blocks: ['role']",
        ]

    def test_validate_honors_dynamic_metadata_overrides(self):
        result = validate_prompt_configuration(
            "MainAgent",
            {
                "static_block_ids": ["role", "communication"],
                "dynamic_block_ids": ["available_skills"],
                "prompt_block_overrides": {"available_skills": {"enabled": False}},
                "role": ExecutionType.AGENT,
            },
        )

        assert result["valid"] is False
        assert result["errors"] == ["Unknown dynamic prompt blocks: ['available_skills']"]

    def test_validate_uses_configurable_dynamic_catalog(self, monkeypatch):
        from framework.prompts.builder import prompt_builder as prompt_builder_module

        monkeypatch.setattr(
            prompt_builder_module,
            "get_configurable_dynamic_block_ids",
            lambda *_args, **_kwargs: ["optional_context"],
        )

        result = validate_prompt_configuration(
            "MainAgent",
            {
                "static_block_ids": [],
                "dynamic_block_ids": ["optional_context"],
                "role": ExecutionType.AGENT,
            },
        )

        assert result["valid"] is True
        assert result["errors"] == []

    def test_validate_honors_static_metadata_overrides(self):
        result = validate_prompt_configuration(
            "MainAgent",
            {
                "static_block_ids": ["role", "communication"],
                "dynamic_block_ids": [],
                "prompt_block_overrides": {"role": {"type": "static", "enabled": False}},
                "role": ExecutionType.AGENT,
            },
        )

        assert result["valid"] is False
        assert result["errors"] == ["Unknown static prompt blocks: ['role']"]

    def test_build_prompt_preview(self):
        """Preview returns expected structure."""
        preview = build_prompt_preview(
            agent_name="MainAgent",
            role=ExecutionType.AGENT,
            static_block_ids=["role", "communication"],
            custom_instructions="Test",
        )

        assert "preview" in preview
        assert "blocks_used" in preview
        assert "estimated_tokens" in preview

    def test_build_prompt_preview_renders_in_canonical_order(self):
        # ``static_block_ids`` is a SET of enabled blocks. Render order is driven
        # by the folder's ``NN-name`` numeric prefix (see
        # framework/prompts/discovery.py), so caller input order must not
        # affect the rendered prompt — otherwise two tenants that persist
        # the same selection in different orders would each blow their own
        # prompt cache without any real configuration difference.
        preview_a = build_prompt_preview(
            agent_name="MainAgent",
            role=ExecutionType.AGENT,
            static_block_ids=["communication", "role"],
        )
        preview_b = build_prompt_preview(
            agent_name="MainAgent",
            role=ExecutionType.AGENT,
            static_block_ids=["role", "communication"],
        )

        # ``20-role/`` is ordered before ``40-communication/`` on disk, so
        # that's the render order regardless of caller input.
        assert preview_a["preview"].index("<role>") < preview_a["preview"].index("<communication>")
        assert preview_a["preview"] == preview_b["preview"]
        assert preview_a["blocks_used"] == preview_b["blocks_used"]

    def test_build_prompt_preview_honors_static_content_overrides(self):
        preview = build_prompt_preview(
            agent_name="MainAgent",
            role=ExecutionType.AGENT,
            static_block_ids=["role"],
            prompt_block_overrides={"role": {"type": "static", "enabled": True, "content": "Tenant role."}},
        )

        assert preview["blocks_used"] == ["role"]
        assert "<role>\nTenant role.\n</role>" in preview["preview"]

    def test_build_prompt_preview_ignores_non_targeted_static_content_override(self):
        preview = build_prompt_preview(
            agent_name="MainAgent",
            role=ExecutionType.AGENT,
            static_block_ids=["role"],
            prompt_block_overrides={
                "role": {
                    "type": "static",
                    "agents": ["OtherAgent"],
                    "enabled": True,
                    "content": "Other role.",
                }
            },
        )

        assert preview["blocks_used"] == ["role"]
        assert "Other role." not in preview["preview"]

    def test_build_prompt_preview_rejects_disabled_static_overrides(self):
        with pytest.raises(ValueError, match="Unknown static prompt blocks"):
            build_prompt_preview(
                agent_name="MainAgent",
                role=ExecutionType.AGENT,
                static_block_ids=["role"],
                prompt_block_overrides={"role": {"type": "static", "enabled": False, "content": "Tenant role."}},
            )

    def test_get_block_details_returns_prompt_block_shape(self):
        details = get_block_details("role", "MainAgent", role=ExecutionType.AGENT)

        assert details is not None
        assert details["block_type"] == "static"
        assert "description" in details
        assert len(details["description"]) > 0  # Descriptions are now populated

    def test_list_prompt_blocks_without_agent_returns_agent_specific_blocks(self):
        blocks = list_prompt_blocks()

        assert any(block.id == "action_guidance" for block in blocks)

    def test_list_prompt_blocks_honors_dynamic_metadata_overrides(self, monkeypatch):
        from framework.prompts.builder import prompt_builder as prompt_builder_module

        regs = [
            PromptBlockRegistration(
                name="role",
                content="role",
                agents=["TestAgent"],
                configurable=True,
                order=20,
            ),
            PromptBlockRegistration(
                name="disabled_context",
                agents=["TestAgent"],
                builder=lambda: None,
                configurable=True,
                order=30,
            ),
            PromptBlockRegistration(
                name="retargeted_context",
                agents=["OtherAgent"],
                builder=lambda: None,
                configurable=True,
                order=40,
            ),
        ]
        monkeypatch.setattr(prompt_builder_module.prompt_block_registry, "list", lambda *_args, **_kwargs: regs)

        blocks = list_prompt_blocks(
            "TestAgent",
            prompt_block_overrides={
                "disabled_context": {"enabled": False},
                "retargeted_context": {"agents": ["TestAgent"], "enabled": True, "order": 10},
            },
        )

        assert [block.id for block in blocks] == ["retargeted_context", "role", CUSTOM_INSTRUCTIONS_BLOCK_ID]
        assert blocks[0].agents == ["TestAgent"]
        assert blocks[0].order == 10

    def test_list_prompt_blocks_ignores_non_targeted_disabled_override(self, monkeypatch):
        from framework.prompts.builder import prompt_builder as prompt_builder_module

        regs = [
            PromptBlockRegistration(
                name="shared_context",
                agents=["TestAgent"],
                builder=lambda: None,
                configurable=True,
                order=20,
            )
        ]
        monkeypatch.setattr(prompt_builder_module.prompt_block_registry, "list", lambda *_args, **_kwargs: regs)

        blocks = list_prompt_blocks(
            "TestAgent",
            prompt_block_overrides={"shared_context": {"agents": ["OtherAgent"], "enabled": False, "order": 1}},
        )

        assert [block.id for block in blocks] == ["shared_context", CUSTOM_INSTRUCTIONS_BLOCK_ID]
        assert blocks[0].agents == ["TestAgent"]
        assert blocks[0].order == 20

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
                "base_role": {"type": "static", "enabled": False},
                "retargeted_role": {"type": "static", "agents": ["TestAgent"], "enabled": True, "order": 10},
            },
        )

        assert blocks == ["retargeted_role"]

    def test_get_block_details_honors_dynamic_metadata_overrides(self, monkeypatch):
        from framework.prompts.builder import prompt_builder as prompt_builder_module

        reg = PromptBlockRegistration(
            name="retargeted_context",
            agents=["OtherAgent"],
            builder=lambda: None,
            configurable=True,
            order=40,
            description="Original description",
        )
        monkeypatch.setattr(prompt_builder_module.prompt_block_registry, "list", lambda *_args, **_kwargs: [reg])
        monkeypatch.setattr(
            prompt_builder_module.prompt_block_registry,
            "get_block",
            lambda block_id: reg if block_id == "retargeted_context" else None,
        )
        monkeypatch.setattr(prompt_builder_module.prompt_block_registry, "render_block_sync", lambda *_args: "")

        details = get_block_details(
            "retargeted_context",
            "TestAgent",
            prompt_block_overrides={
                "retargeted_context": {
                    "agents": ["TestAgent"],
                    "description": "DB description",
                    "enabled": True,
                    "order": 10,
                    "tags": ["db"],
                }
            },
        )

        assert details is not None
        assert details["description"] == "DB description"
        assert details["agents"] == ["TestAgent"]
        assert details["order"] == 10
        assert details["tags"] == ["db"]

        assert (
            get_block_details(
                "retargeted_context",
                "TestAgent",
                prompt_block_overrides={"retargeted_context": {"agents": ["TestAgent"], "enabled": False}},
            )
            is None
        )

    def test_get_block_details_honors_static_content_override(self, monkeypatch):
        from framework.prompts.builder import prompt_builder as prompt_builder_module

        reg = PromptBlockRegistration(
            name="role",
            agents=["TestAgent"],
            content="Code role.",
            configurable=True,
            order=20,
            description="Original description",
        )
        monkeypatch.setattr(prompt_builder_module.prompt_block_registry, "list", lambda *_args, **_kwargs: [reg])
        monkeypatch.setattr(
            prompt_builder_module.prompt_block_registry,
            "get_block",
            lambda block_id: reg if block_id == "role" else None,
        )

        details = get_block_details(
            "role",
            "TestAgent",
            prompt_block_overrides={
                "role": {
                    "agents": ["TestAgent"],
                    "content": "Tenant role.",
                    "description": "DB role",
                    "enabled": True,
                    "order": 10,
                    "type": "static",
                }
            },
        )

        assert details is not None
        assert details["body"] == "Tenant role."
        assert details["content"] == "Tenant role."
        assert details["description"] == "DB role"
        assert details["order"] == 10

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

    def test_decorator_role_without_explicit_blocks_includes_role_block(self):
        from framework.decorators._prompt_assembly import build_system_prompt_from_decorator

        prompt = build_system_prompt_from_decorator(
            agent_name="RecordsAgent",
            execution_role=ExecutionType.SUB_AGENT.value,
            system_prompt=None,
            role="Custom delegated role",
            blocks=None,
            block_overrides=None,
        )

        assert prompt is not None
        assert "Custom delegated role" in prompt

    def test_decorator_role_without_explicit_blocks_rejects_duplicate_role_block(self, monkeypatch):
        from framework.decorators._prompt_assembly import build_system_prompt_from_decorator
        from framework.prompts.errors import PromptBlockContractError

        monkeypatch.setattr(
            "framework.prompts.agent_blocks.get_agent_blocks",
            lambda _agent_name, **_kwargs: ["role", "role"],
        )

        with pytest.raises(PromptBlockContractError, match="duplicate blocks value 'role'"):
            build_system_prompt_from_decorator(
                agent_name="RecordsAgent",
                system_prompt=None,
                role="Custom delegated role",
                blocks=None,
                block_overrides=None,
            )


if __name__ == "__main__":
    pytest.main([__file__])
