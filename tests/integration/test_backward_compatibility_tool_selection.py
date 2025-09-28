"""
Backward compatibility tests for tool selection implementation.

Ensures that existing functionality continues to work after tool selection feature.
"""

import pytest
from unittest.mock import Mock, patch, AsyncMock

from app.endpoints.shared import BaseAgentRequest
from framework.utils.kwargs_utils import build_execution_kwargs
from framework.agents.agent import Agent
from framework.tools.tool_manager import ToolManager
from framework.tools.tool import Tool


@pytest.mark.integration
@pytest.mark.core
class TestBackwardCompatibilityToolSelection:
    """Test backward compatibility of tool selection implementation."""

    def test_base_agent_request_without_selected_tools(self):
        """Test BaseAgentRequest works exactly as before without selected_tools."""
        # This mimics how existing code creates requests - no selected_tools field
        request_data = {
            "message": "Help me with a task",
            "conversation_id": "conv-12345",
            "message_id": "msg-67890",
            "stream": True,
            "verbose": False,
            "enable_retrieval": True,
            "enable_planning": False,
            "model_override": "openai/gpt-4o"  # Use proper model name
        }

        # Should work exactly as before
        request = BaseAgentRequest(**request_data)

        # Verify all existing fields work
        assert request.message == "Help me with a task"
        assert request.conversation_id == "conv-12345"
        assert request.message_id == "msg-67890"
        assert request.stream is True
        assert request.verbose is False
        assert request.enable_retrieval is True
        assert request.enable_planning is False
        assert request.model_override == "openai/gpt-4o"

        # New field should default to None
        assert request.selected_tools is None

    def test_kwargs_utils_backward_compatibility(self):
        """Test build_execution_kwargs works exactly as before."""
        request = Mock()
        request.message = "Test message"
        request.stream = True
        request.verbose = False
        request.conversation_history = []
        request.max_turns = 10
        request.enable_retrieval = True
        request.model_override = "openai/gpt-4"

        # Simulate old request without selected_tools attribute
        if hasattr(request, 'selected_tools'):
            delattr(request, 'selected_tools')

        # Should work exactly as before
        kwargs = build_execution_kwargs(request)

        # Verify existing functionality preserved
        assert kwargs["stream"] is True
        assert kwargs["verbose"] is False
        assert kwargs["max_turns"] == 10
        assert kwargs["enable_retrieval"] is True
        assert kwargs["model_override"] == "openai/gpt-4"

        # selected_tools should not appear when not provided
        assert "selected_tools" not in kwargs

    def test_tool_manager_existing_methods_unchanged(self):
        """Test that existing ToolManager methods work exactly as before."""
        tool_manager = ToolManager("BackwardCompatAgent")

        # Create a realistic mock tool
        mock_tool = Mock(spec=Tool)
        mock_tool.name = "test_tool"
        mock_tool.id = "test-tool-id"
        mock_tool.description = "Test tool"
        mock_tool.args_schema = None
        mock_tool.role = "tool"
        mock_tool.tags = ["test"]
        mock_tool.group = "test_group"
        mock_tool.icon = None
        mock_tool.input_schema_openai = {"type": "object", "properties": {}}
        mock_tool.get_tool_definition.return_value = {
            "type": "function",
            "function": {
                "name": "test_tool",
                "description": "Test tool",
                "parameters": {"type": "object", "properties": {}}
            }
        }

        # Register tool using existing method
        tool_manager.register_tool(mock_tool)

        # All existing methods should work unchanged
        assert len(tool_manager.list_tools()) == 1
        assert len(tool_manager.get_openai_tools()) == 1
        assert len(tool_manager.get_tool_definitions()) == 1
        assert tool_manager.get_tool("test_tool") is mock_tool
        assert tool_manager.get_tool_by_id("test-tool-id") is mock_tool

    def test_agent_chat_method_backward_compatibility(self):
        """Test Agent.chat method works without selected_tools parameter."""
        agent = Agent(
            name="BackwardCompatAgent",
            description="Test agent",
            system_prompt="Test system prompt",
            llm_config={"model": "gpt-4", "temperature": 0.7}
        )

        # Verify chat method can be called without selected_tools (existing signature)
        import inspect
        chat_signature = inspect.signature(agent.chat)

        # selected_tools should be optional with default None
        assert 'selected_tools' in chat_signature.parameters
        assert chat_signature.parameters['selected_tools'].default is None

    def test_agent_do_method_signature_backward_compatibility(self):
        """Test Agent._do method signature includes selected_tools parameter."""
        agent = Agent(
            name="BackwardCompatAgent",
            description="Test agent",
            system_prompt="Test system prompt",
            llm_config={"model": "openai/gpt-4", "temperature": 0.7}
        )

        # Verify _do method signature includes selected_tools with default None
        import inspect
        do_signature = inspect.signature(agent._do)

        # selected_tools should be optional with default None
        assert 'selected_tools' in do_signature.parameters
        assert do_signature.parameters['selected_tools'].default is None

    def test_execution_endpoint_kwargs_building_backward_compatibility(self):
        """Test execution endpoint kwargs building preserves existing behavior."""
        # Create request the old way (no selected_tools)
        request_data = {
            "message": "Process this data",
            "conversation_id": "conv-abc123",
            "message_id": "msg-def456",
            "stream": True,
            "verbose": True,
            "enable_planning": True,
            "model_override": "openai/gpt-4o-mini"
        }

        request = BaseAgentRequest(**request_data)

        # Build kwargs as the execution endpoint does
        kwargs = build_execution_kwargs(
            request,
            include_ids=False,
            include_capabilities=False,
            additional_overrides=["max_turns", "max_reflection_attempts", "selected_tools"]
        )

        # Should include all existing fields
        assert kwargs["stream"] is True
        assert kwargs["verbose"] is True
        assert kwargs["model_override"] == "openai/gpt-4o-mini"

        # selected_tools should not be included when None
        # (our implementation only adds non-None values to kwargs)
        assert "selected_tools" not in kwargs

    def test_new_feature_is_additive_not_breaking(self):
        """Test that new tool selection feature is purely additive."""
        # Test 1: Old request format still works
        old_request = BaseAgentRequest(
            message="Help me",
            conversation_id="conv-123",
            message_id="msg-456"
        )
        assert old_request.selected_tools is None  # Default value

        # Test 2: New request format works
        new_request = BaseAgentRequest(
            message="Help me",
            conversation_id="conv-123",
            message_id="msg-456",
            selected_tools=["tool1", "tool2"]
        )
        assert new_request.selected_tools == ["tool1", "tool2"]

        # Test 3: Both generate compatible kwargs
        old_kwargs = build_execution_kwargs(old_request)
        new_kwargs = build_execution_kwargs(new_request)

        # Common fields should be identical
        for field in ["stream", "verbose"]:
            assert old_kwargs.get(field) == new_kwargs.get(field)

        # Only difference should be selected_tools
        assert "selected_tools" not in old_kwargs
        assert new_kwargs["selected_tools"] == ["tool1", "tool2"]


@pytest.mark.integration
@pytest.mark.smoke
class TestToolSelectionFeatureEnabled:
    """Smoke tests to verify the new feature works when enabled."""

    def test_selected_tools_field_exists(self):
        """Smoke test: selected_tools field exists and works."""
        request = BaseAgentRequest(
            message="Test",
            conversation_id="test-conv",
            message_id="test-msg",
            selected_tools=["tool_a", "tool_b"]
        )

        assert hasattr(request, 'selected_tools')
        assert request.selected_tools == ["tool_a", "tool_b"]

    def test_tool_manager_has_filtering_methods(self):
        """Smoke test: ToolManager has new filtering methods."""
        tool_manager = ToolManager("TestAgent")

        assert hasattr(tool_manager, 'get_filtered_tools')
        assert hasattr(tool_manager, 'get_filtered_tool_definitions')

        # Methods should be callable
        assert callable(tool_manager.get_filtered_tools)
        assert callable(tool_manager.get_filtered_tool_definitions)

    def test_kwargs_utils_handles_selected_tools(self):
        """Smoke test: kwargs_utils can handle selected_tools."""
        request = Mock()
        request.selected_tools = ["test_tool"]
        request.stream = True
        request.verbose = False

        kwargs = build_execution_kwargs(request)
        assert "selected_tools" in kwargs
        assert kwargs["selected_tools"] == ["test_tool"]