"""
Unit tests for prompt configuration endpoints.

Tests the endpoint logic for prompt configuration management without requiring
a running server, focusing on request/response validation and error handling.
"""

import pytest
from unittest.mock import Mock, patch, MagicMock
from fastapi import HTTPException
from typing import Dict, Any, List

# Import endpoint modules
from app.endpoints.prompts import (
    get_prompt_blocks, get_prompt_configuration, save_prompt_configuration,
    update_prompt_configuration, reset_prompt_configuration, get_prompt_preview,
    validate_prompt_config, get_prompt_block_details,
    get_subagent_prompt_blocks, get_subagent_prompt_configuration,
    save_subagent_prompt_configuration, _get_default_blocks, _get_saved_config, _save_config
)
from app.endpoints.shared import (
    PromptConfigurationRequest, PromptConfigurationResponse, PromptBlocksResponse
)


class TestPromptConfigurationEndpoints:
    """Test prompt configuration endpoint functionality."""
    
    @pytest.fixture
    def mock_agent(self):
        """Create a mock agent for testing."""
        agent = Mock()
        agent.name = "TestAgent"
        agent.get_sub_agent_by_identifier.return_value = None
        return agent
    
    @pytest.fixture
    def mock_sub_agent(self):
        """Create a mock sub-agent for testing."""
        sub_agent = Mock()
        sub_agent.name = "TestSubAgent"
        return sub_agent
    
    @pytest.fixture
    def sample_blocks_data(self):
        """Sample prompt blocks data for testing."""
        return {
            "blocks": [
                {
                    "id": "role",
                    "name": "Agent Role", 
                    "category": "core",
                    "type": "static",
                    "description": "Basic agent role",
                    "tags": ["core"],
                    "priority": 1000,
                    "enabled": True,
                    "configurable": False,
                    "preview": "You are an AI assistant..."
                },
                {
                    "id": "ui_formatting",
                    "name": "UI Formatting",
                    "category": "capabilities", 
                    "type": "static",
                    "description": "UI formatting instructions",
                    "tags": ["ui"],
                    "priority": 500,
                    "enabled": True,
                    "configurable": False,
                    "preview": "Use XML tags for formatting..."
                }
            ],
            "agent_defaults": ["role", "ui_formatting"],
            "available_categories": ["core", "capabilities"]
        }
    
    @pytest.fixture
    def sample_configuration_request(self):
        """Sample configuration request for testing."""
        return PromptConfigurationRequest(
            selected_blocks=["role", "ui_formatting"],
            include_datetime=True,
            include_tools=True,
            custom_instructions="Test instructions"
        )
    
    # Helper function tests
    def test_get_default_blocks(self):
        """Test _get_default_blocks helper function."""
        with patch('app.endpoints.prompts.get_agent_defaults') as mock_get_defaults:
            mock_get_defaults.return_value = {
                "defaults": {
                    "core": ["role", "background"],
                    "capabilities": ["ui_formatting"],
                    "execution": ["planning"],
                    "context": ["datetime"]
                }
            }
            
            result = _get_default_blocks("TestAgent")
            
            expected = ["role", "background", "ui_formatting", "planning", "datetime"]
            assert result == expected
            mock_get_defaults.assert_called_once_with("TestAgent")
    
    @patch('app.endpoints.prompts._saved_configurations', {})
    def test_get_saved_config_no_saved(self):
        """Test _get_saved_config when no configuration is saved."""
        with patch('app.endpoints.prompts._get_default_blocks') as mock_defaults:
            mock_defaults.return_value = ["role", "background"]
            
            result = _get_saved_config("agent123", "TestAgent")
            
            assert isinstance(result, PromptConfigurationResponse)
            assert result.agent_name == "TestAgent"
            assert result.selected_blocks == ["role", "background"]
            assert result.include_datetime is True
            assert result.include_tools is True
            assert result.custom_instructions is None
            assert result.last_updated is None
    
    @patch('app.endpoints.prompts._saved_configurations', {
        "agent123": {
            "selected_blocks": ["role", "ui_formatting"],
            "include_datetime": False,
            "include_tools": True,
            "custom_instructions": "Saved instructions",
            "last_updated": "2024-01-15T10:30:00Z"
        }
    })
    def test_get_saved_config_with_saved(self):
        """Test _get_saved_config when configuration exists."""
        result = _get_saved_config("agent123", "TestAgent")
        
        assert isinstance(result, PromptConfigurationResponse)
        assert result.agent_name == "TestAgent"
        assert result.selected_blocks == ["role", "ui_formatting"]
        assert result.include_datetime is False
        assert result.include_tools is True
        assert result.custom_instructions == "Saved instructions"
        assert result.last_updated == "2024-01-15T10:30:00Z"
    
    @patch('app.endpoints.prompts._saved_configurations', {})
    def test_save_config_success(self, sample_configuration_request):
        """Test _save_config with valid configuration."""
        with patch('app.endpoints.prompts.validate_prompt_configuration') as mock_validate:
            mock_validate.return_value = {"valid": True, "errors": [], "warnings": []}
            
            result = _save_config("agent123", "TestAgent", sample_configuration_request)
            
            assert isinstance(result, PromptConfigurationResponse)
            assert result.agent_name == "TestAgent"
            assert result.selected_blocks == ["role", "ui_formatting"]
            assert result.custom_instructions == "Test instructions"
            assert result.last_updated is not None
            
            # Check that configuration was saved
            from app.endpoints.prompts import _saved_configurations
            assert "agent123" in _saved_configurations
    
    def test_save_config_validation_failure(self, sample_configuration_request):
        """Test _save_config with invalid configuration."""
        with patch('app.endpoints.prompts.validate_prompt_configuration') as mock_validate:
            mock_validate.return_value = {
                "valid": False, 
                "errors": ["Missing required block"],
                "warnings": []
            }
            
            with pytest.raises(HTTPException) as exc_info:
                _save_config("agent123", "TestAgent", sample_configuration_request)
            
            assert exc_info.value.status_code == 400
            assert "Missing required block" in str(exc_info.value.detail)
    
    # Endpoint tests
    @pytest.mark.asyncio
    async def test_get_prompt_blocks_success(self, mock_agent, sample_blocks_data):
        """Test get_prompt_blocks endpoint success."""
        with patch('app.endpoints.prompts.get_agent_by_id') as mock_get_agent, \
             patch('app.endpoints.prompts.list_prompt_blocks') as mock_list_blocks, \
             patch('app.endpoints.prompts.get_agent_defaults') as mock_get_defaults:
            
            mock_get_agent.return_value = mock_agent
            
            # Mock the blocks data
            mock_blocks = [Mock() for _ in sample_blocks_data["blocks"]]
            for i, block in enumerate(mock_blocks):
                block.dict.return_value = sample_blocks_data["blocks"][i]
                block.category = sample_blocks_data["blocks"][i]["category"]
            
            mock_list_blocks.return_value = mock_blocks
            mock_get_defaults.return_value = {"defaults": {"core": ["role"]}}
            
            result = await get_prompt_blocks("agent123")
            
            assert isinstance(result, PromptBlocksResponse)
            assert len(result.blocks) == 2
            assert result.agent_defaults == ["role"]
            assert "core" in result.available_categories
            assert "capabilities" in result.available_categories
    
    @pytest.mark.asyncio
    async def test_get_prompt_configuration_success(self, mock_agent):
        """Test get_prompt_configuration endpoint success."""
        with patch('app.endpoints.prompts.get_agent_by_id') as mock_get_agent, \
             patch('app.endpoints.prompts._get_saved_config') as mock_get_config:
            
            mock_get_agent.return_value = mock_agent
            mock_response = PromptConfigurationResponse(
                agent_name="TestAgent",
                selected_blocks=["role", "background"],
                include_datetime=True,
                include_tools=True,
                custom_instructions=None,
                last_updated=None
            )
            mock_get_config.return_value = mock_response
            
            result = await get_prompt_configuration("agent123")
            
            assert isinstance(result, PromptConfigurationResponse)
            assert result.agent_name == "TestAgent"
            mock_get_config.assert_called_once_with("agent123", "TestAgent")
    
    @pytest.mark.asyncio
    async def test_save_prompt_configuration_success(self, mock_agent, sample_configuration_request):
        """Test save_prompt_configuration endpoint success."""
        with patch('app.endpoints.prompts.get_agent_by_id') as mock_get_agent, \
             patch('app.endpoints.prompts._save_config') as mock_save_config:
            
            mock_get_agent.return_value = mock_agent
            mock_response = PromptConfigurationResponse(
                agent_name="TestAgent",
                selected_blocks=["role", "ui_formatting"],
                include_datetime=True,
                include_tools=True,
                custom_instructions="Test instructions",
                last_updated="2024-01-15T10:30:00Z"
            )
            mock_save_config.return_value = mock_response
            
            result = await save_prompt_configuration("agent123", sample_configuration_request)
            
            assert isinstance(result, PromptConfigurationResponse)
            assert result.agent_name == "TestAgent"
            mock_save_config.assert_called_once_with("agent123", "TestAgent", sample_configuration_request)
    
    @pytest.mark.asyncio 
    async def test_get_prompt_preview_success(self, mock_agent, sample_configuration_request):
        """Test get_prompt_preview endpoint success."""
        with patch('app.endpoints.prompts.get_agent_by_id') as mock_get_agent, \
             patch('app.endpoints.prompts.build_prompt_preview') as mock_build_preview:
            
            mock_get_agent.return_value = mock_agent
            mock_preview_data = {
                "preview": "Preview text...",
                "full_prompt": "Full prompt text...",
                "blocks_used": ["role", "ui_formatting"],
                "estimated_tokens": 150,
                "metadata": {"total_blocks": 2}
            }
            mock_build_preview.return_value = mock_preview_data
            
            result = await get_prompt_preview("agent123", sample_configuration_request)
            
            assert result == mock_preview_data
            mock_build_preview.assert_called_once_with(
                agent_name="TestAgent",
                selected_blocks=["role", "ui_formatting"],
                include_datetime=True,
                include_tools=True,
                custom_instructions="Test instructions",
                block_overrides=None,
                custom_blocks=None,
                block_order=None,
                agent_instance=mock_get_agent.return_value
            )
    
    @pytest.mark.asyncio
    async def test_subagent_prompt_blocks_success(self, mock_agent, mock_sub_agent, sample_blocks_data):
        """Test get_subagent_prompt_blocks endpoint success."""
        with patch('app.endpoints.prompts.get_agent_by_id') as mock_get_agent, \
             patch('app.endpoints.prompts.list_prompt_blocks') as mock_list_blocks, \
             patch('app.endpoints.prompts._get_default_blocks') as mock_get_defaults:
            
            mock_get_agent.return_value = mock_agent
            mock_agent.get_sub_agent_by_identifier.return_value = mock_sub_agent
            
            # Mock the blocks data
            mock_blocks = [Mock() for _ in sample_blocks_data["blocks"]]
            for i, block in enumerate(mock_blocks):
                block.dict.return_value = sample_blocks_data["blocks"][i]
                block.category = sample_blocks_data["blocks"][i]["category"]
            
            mock_list_blocks.return_value = mock_blocks
            mock_get_defaults.return_value = ["role", "ui_formatting"]
            
            result = await get_subagent_prompt_blocks("agent123", "subagent456")
            
            assert isinstance(result, PromptBlocksResponse)
            assert len(result.blocks) == 2
            mock_agent.get_sub_agent_by_identifier.assert_called_once_with("subagent456")
    
    @pytest.mark.asyncio
    async def test_subagent_not_found(self, mock_agent):
        """Test sub-agent endpoints when sub-agent is not found."""
        with patch('app.endpoints.prompts.get_agent_by_id') as mock_get_agent:
            mock_get_agent.return_value = mock_agent
            mock_agent.get_sub_agent_by_identifier.return_value = None
            
            with pytest.raises(HTTPException) as exc_info:
                await get_subagent_prompt_blocks("agent123", "nonexistent")
            
            assert exc_info.value.status_code == 404
            assert "Sub-agent 'nonexistent' not found" in str(exc_info.value.detail)
    
    @pytest.mark.asyncio
    async def test_endpoint_error_handling(self, sample_configuration_request):
        """Test endpoint error handling when underlying functions fail."""
        with patch('app.endpoints.prompts.get_agent_by_id') as mock_get_agent:
            mock_get_agent.side_effect = Exception("Test error")
            
            with pytest.raises(HTTPException) as exc_info:
                await get_prompt_configuration("agent123")
            
            assert exc_info.value.status_code == 500
            assert "Test error" in str(exc_info.value.detail)
    
    @pytest.mark.asyncio
    @patch('app.endpoints.prompts._saved_configurations', {"agent123": {"test": "data"}})
    async def test_reset_prompt_configuration(self, mock_agent):
        """Test reset_prompt_configuration endpoint."""
        with patch('app.endpoints.prompts.get_agent_by_id') as mock_get_agent, \
             patch('app.endpoints.prompts._get_saved_config') as mock_get_config:
            
            mock_get_agent.return_value = mock_agent
            mock_response = PromptConfigurationResponse(
                agent_name="TestAgent",
                selected_blocks=["role", "background"],
                include_datetime=True,
                include_tools=True,
                custom_instructions=None,
                last_updated=None
            )
            mock_get_config.return_value = mock_response
            
            result = await reset_prompt_configuration("agent123")
            
            # Check that saved configuration was removed
            from app.endpoints.prompts import _saved_configurations
            assert "agent123" not in _saved_configurations
            
            assert isinstance(result, PromptConfigurationResponse)
            mock_get_config.assert_called_once_with("agent123", "TestAgent") 