"""
Tests for the modular prompt system.

This module tests the new modular prompt building functionality,
including block assembly, context injection, and API functions.
"""

import pytest
from unittest.mock import Mock, MagicMock

from framework.prompts.builder.prompt_builder import PromptBuilder
from framework.prompts.builder.registry import AgentRegistry, get_agent_defaults
from framework.prompts.models.builder_models import (
    PromptBlockCategory, 
    PromptBlockType,
    PromptAssemblyResult
)
from framework.prompts.models.prompt_models import UserContext, TeamContext
from framework.prompts.api import (
    list_prompt_blocks,
    build_prompt_preview,
    validate_prompt_configuration
)
from framework.prompts import get_modular_system_prompt


class TestPromptBuilder:
    """Test the PromptBuilder class."""
    
    def test_builder_initialization(self):
        """Test that PromptBuilder initializes correctly."""
        builder = PromptBuilder("test_agent")
        
        assert builder.agent_name == "test_agent"
        assert len(builder.blocks) > 0  # Should have default blocks
        assert builder.include_datetime is True
        assert builder.include_tools is True
    
    def test_add_remove_blocks(self):
        """Test adding and removing blocks."""
        builder = PromptBuilder("test_agent")
        initial_count = len(builder.blocks)
        
        # Add a new block
        builder.add_block(
            "test_block",
            "Test Block", 
            PromptBlockCategory.CORE,
            content="<test>This is a test block</test>"
        )
        
        assert len(builder.blocks) == initial_count + 1
        assert "test_block" in builder.blocks
        
        # Remove the block
        builder.remove_block("test_block")
        assert "test_block" not in builder.blocks
        assert len(builder.blocks) == initial_count
    
    def test_context_injection(self):
        """Test adding context data."""
        builder = PromptBuilder("test_agent")
        
        user_context = UserContext(
            name="John Doe",
            title="Customer Success Manager",
            use_case="Churn prediction"
        )
        
        builder.add_context("user", user_context)
        assert "user" in builder.context_data
        assert builder.context_data["user"].name == "John Doe"
    
    def test_build_prompt(self):
        """Test building a complete prompt."""
        builder = PromptBuilder("test_agent")
        
        # Mock tool manager
        tool_manager = Mock()
        tool_manager.list_tools.return_value = []
        
        result = builder.build(tool_manager=tool_manager)
        
        assert isinstance(result, PromptAssemblyResult)
        assert result.prompt is not None
        assert len(result.prompt) > 0
        assert len(result.blocks_used) > 0
        assert result.tokens_estimated > 0
    
    def test_block_priorities(self):
        """Test that blocks are ordered by priority."""
        builder = PromptBuilder("test_agent")
        
        # Add blocks with different priorities
        builder.add_block("high_priority", "High", PromptBlockCategory.CORE, 
                         content="High priority", priority=1000)
        builder.add_block("low_priority", "Low", PromptBlockCategory.CORE,
                         content="Low priority", priority=100)
        
        tool_manager = Mock()
        tool_manager.list_tools.return_value = []
        
        result = builder.build(tool_manager=tool_manager)
        
        # High priority block should appear before low priority
        high_index = result.prompt.find("High priority")
        low_index = result.prompt.find("Low priority")
        assert high_index < low_index
    
    def test_block_enable_disable(self):
        """Test enabling and disabling blocks."""
        builder = PromptBuilder("test_agent")
        
        # Disable a block
        if "role" in builder.blocks:
            builder.blocks["role"].enabled = False
        
        tool_manager = Mock()
        tool_manager.list_tools.return_value = []
        
        result = builder.build(tool_manager=tool_manager)
        
        # Role block should not be in the result
        assert "role" not in result.blocks_used


class TestAgentRegistry:
    """Test the AgentRegistry functionality."""
    
    def test_get_defaults(self):
        """Test getting agent defaults."""
        defaults = AgentRegistry.get_defaults("MasterAgent")
        
        assert isinstance(defaults, dict)
        assert "core" in defaults
        assert "capabilities" in defaults
        assert isinstance(defaults["core"], list)
        assert len(defaults["core"]) > 0
    
    def test_unknown_agent_defaults(self):
        """Test getting defaults for unknown agent."""
        defaults = AgentRegistry.get_defaults("UnknownAgent")
        
        # Should fallback to default configuration
        default_defaults = AgentRegistry.get_defaults("default")
        assert defaults == default_defaults
    
    def test_get_all_block_ids(self):
        """Test getting all block IDs for an agent."""
        block_ids = AgentRegistry.get_all_block_ids("MasterAgent")
        
        assert isinstance(block_ids, list)
        assert len(block_ids) > 0
        assert "role" in block_ids  # Should have core blocks
    
    def test_register_agent(self):
        """Test registering a new agent."""
        new_config = {
            "core": ["role", "background"],
            "capabilities": ["ui_formatting"],
            "execution": [],
            "context": []
        }
        
        AgentRegistry.register_agent("test_new_agent", new_config)
        
        retrieved_config = AgentRegistry.get_defaults("test_new_agent")
        assert retrieved_config == new_config


class TestAPIFunctions:
    """Test the API functions for frontend integration."""
    
    def test_list_prompt_blocks(self):
        """Test listing prompt blocks."""
        blocks = list_prompt_blocks("MasterAgent")
        
        assert isinstance(blocks, list)
        assert len(blocks) > 0
        
        # Check structure of first block
        block = blocks[0]
        assert hasattr(block, 'id')
        assert hasattr(block, 'label')
        assert hasattr(block, 'description')
        assert hasattr(block, 'category')
    
    def test_build_prompt_preview(self):
        """Test building a prompt preview."""
        selected_blocks = ["role", "background", "communication"]
        
        preview = build_prompt_preview(
            agent_name="test_agent",
            selected_blocks=selected_blocks,
            include_datetime=True,
            custom_instructions="Test instructions",
            agent_instance=None  # No agent instance for test
        )
        
        assert isinstance(preview, dict)
        assert "preview" in preview
        assert "full_prompt" in preview
        assert "blocks_used" in preview
        assert "estimated_tokens" in preview
        
        # Should contain selected blocks
        for block_id in selected_blocks:
            assert block_id in preview["blocks_used"]
    
    def test_validate_prompt_configuration(self):
        """Test prompt configuration validation."""
        config = {
            "selected_blocks": ["role", "communication"]
        }
        
        result = validate_prompt_configuration("test_agent", config)
        
        assert isinstance(result, dict)
        assert "valid" in result
        assert "errors" in result
        assert "warnings" in result
        assert isinstance(result["valid"], bool)
    
    def test_validate_empty_configuration(self):
        """Test validation with empty configuration."""
        config = {"selected_blocks": []}
        
        result = validate_prompt_configuration("test_agent", config)
        
        assert result["valid"] is False
        assert len(result["errors"]) > 0


class TestModularSystemPrompt:
    """Test the modular system prompt function."""
    
    def test_get_modular_system_prompt(self):
        """Test getting a modular system prompt."""
        # Mock tool manager
        tool_manager = Mock()
        tool_manager.list_tools.return_value = []
        
        prompt = get_modular_system_prompt(
            agent_name="MasterAgent",
            tool_manager=tool_manager,
            include_date=True
        )
        
        assert isinstance(prompt, str)
        assert len(prompt) > 0
        
        # Should contain XML tags for blocks
        assert "<role>" in prompt or "<background>" in prompt
    
    def test_modular_vs_legacy_compatibility(self):
        """Test that modular system produces reasonable output compared to legacy."""
        from framework.prompts import get_system_prompt
        
        # Mock tool manager
        tool_manager = Mock()
        tool_manager.list_tools.return_value = []
        
        # Get legacy prompt
        legacy_prompt = get_system_prompt(
            agent_name="MasterAgent",
            tool_manager=tool_manager,
            include_date=True,
            use_modular_system=False
        )
        
        # Get modular prompt
        modular_prompt = get_system_prompt(
            agent_name="MasterAgent", 
            tool_manager=tool_manager,
            include_date=True,
            use_modular_system=True
        )
        
        # Both should be substantial prompts
        assert len(legacy_prompt) > 100
        assert len(modular_prompt) > 100
        
        # Both should contain key elements
        assert "assistant" in legacy_prompt.lower()
        assert "assistant" in modular_prompt.lower()


class TestErrorHandling:
    """Test error handling in the modular system."""
    
    def test_missing_generator_function(self):
        """Test handling of missing generator functions."""
        builder = PromptBuilder("test_agent")
        
        # Add block with non-existent generator
        builder.add_block(
            "bad_block",
            "Bad Block",
            PromptBlockCategory.CORE,
            generator="non_existent_function"
        )
        
        tool_manager = Mock()
        tool_manager.list_tools.return_value = []
        
        # Should not crash, should just skip the bad block
        result = builder.build(tool_manager=tool_manager)
        assert isinstance(result, PromptAssemblyResult)
        assert "bad_block" not in result.blocks_used
    
    def test_invalid_block_content(self):
        """Test handling of invalid block content."""
        builder = PromptBuilder("test_agent")
        
        # Add block with None content
        builder.add_block(
            "empty_block",
            "Empty Block", 
            PromptBlockCategory.CORE,
            content=None
        )
        
        tool_manager = Mock()
        tool_manager.list_tools.return_value = []
        
        # Should handle gracefully
        result = builder.build(tool_manager=tool_manager)
        assert isinstance(result, PromptAssemblyResult)


if __name__ == "__main__":
    pytest.main([__file__]) 