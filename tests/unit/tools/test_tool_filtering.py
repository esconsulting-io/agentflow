"""
Unit tests for tool filtering functionality.

Tests the core tool filtering logic in isolation without dependencies on
external services or databases.
"""

import pytest
from unittest.mock import MagicMock, patch, Mock

from framework.tools.tool_manager import ToolManager
from framework.tools.tool import Tool
from framework.utils.kwargs_utils import build_execution_kwargs
from app.endpoints.shared import BaseAgentRequest


@pytest.mark.unit
@pytest.mark.core
class TestToolManagerFiltering:
    """Test ToolManager tool filtering functionality."""

    def setup_method(self):
        """Set up test fixtures."""
        self.agent_name = "TestAgent"
        self.tool_manager = ToolManager(self.agent_name)

        # Create mock tools for testing
        self.mock_tools = []
        for i in range(3):
            mock_tool = Mock(spec=Tool)
            mock_tool.name = f"tool_{i}"
            mock_tool.id = f"tool-id-{i}"
            mock_tool.description = f"Test tool {i}"
            mock_tool.input_schema_openai = {"type": "object", "properties": {}}
            mock_tool.role = "tool"
            mock_tool.tags = ["test"]
            mock_tool.group = "test_group"
            mock_tool.icon = None
            mock_tool.get_tool_definition.return_value = {
                "type": "function",
                "function": {
                    "name": f"tool_{i}",
                    "description": f"Test tool {i}",
                    "parameters": {"type": "object", "properties": {}}
                }
            }
            self.mock_tools.append(mock_tool)
            self.tool_manager.register_tool(mock_tool)

    def test_get_filtered_tools_with_none_returns_all(self):
        """Test that None filter returns all tools."""
        result = self.tool_manager.get_filtered_tools(tool_filter=None, format="names")
        expected = ["tool_0", "tool_1", "tool_2"]
        assert result == expected

    def test_get_filtered_tools_by_name(self):
        """Test filtering tools by name."""
        result = self.tool_manager.get_filtered_tools(
            tool_filter=["tool_0", "tool_2"], format="names"
        )
        expected = ["tool_0", "tool_2"]
        assert set(result) == set(expected)

    def test_get_filtered_tools_by_id(self):
        """Test filtering tools by ID."""
        result = self.tool_manager.get_filtered_tools(
            tool_filter=["tool-id-0", "tool-id-2"], format="names"
        )
        expected = ["tool_0", "tool_2"]
        assert set(result) == set(expected)

    def test_get_filtered_tools_mixed_name_and_id(self):
        """Test filtering tools by both name and ID."""
        result = self.tool_manager.get_filtered_tools(
            tool_filter=["tool_0", "tool-id-2"], format="names"
        )
        expected = ["tool_0", "tool_2"]
        assert set(result) == set(expected)

    def test_get_filtered_tools_invalid_filter(self):
        """Test filtering with invalid tool names/IDs returns empty list."""
        result = self.tool_manager.get_filtered_tools(
            tool_filter=["nonexistent_tool"], format="names"
        )
        assert result == []

    def test_get_filtered_tools_openai_format(self):
        """Test filtering tools returns correct OpenAI format."""
        result = self.tool_manager.get_filtered_tools(
            tool_filter=["tool_0"], format="openai"
        )
        assert len(result) == 1
        assert result[0]["type"] == "function"
        assert result[0]["function"]["name"] == "tool_0"

    def test_get_filtered_tools_internal_format(self):
        """Test filtering tools returns correct internal format."""
        result = self.tool_manager.get_filtered_tools(
            tool_filter=["tool_0"], format="internal"
        )
        assert len(result) == 1
        assert result[0]["name"] == "tool_0"
        assert result[0]["id"] == "tool-id-0"

    def test_get_filtered_tools_api_format(self):
        """Test filtering tools returns correct API format."""
        result = self.tool_manager.get_filtered_tools(
            tool_filter=["tool_0"], format="api"
        )
        assert len(result) == 1
        assert result[0]["name"] == "tool_0"
        assert result[0]["id"] == "tool-id-0"
        assert "parameters" in result[0]

    def test_get_filtered_tools_objects_format(self):
        """Test filtering tools returns correct objects format."""
        result = self.tool_manager.get_filtered_tools(
            tool_filter=["tool_0"], format="objects"
        )
        assert len(result) == 1
        assert result[0].name == "tool_0"

    def test_get_filtered_tool_definitions(self):
        """Test get_filtered_tool_definitions convenience method."""
        result = self.tool_manager.get_filtered_tool_definitions(
            tool_filter=["tool_0"]
        )
        assert len(result) == 1
        assert result[0]["type"] == "function"
        assert result[0]["function"]["name"] == "tool_0"

    def test_get_filtered_tools_empty_filter(self):
        """Test filtering with empty list returns no tools."""
        result = self.tool_manager.get_filtered_tools(
            tool_filter=[], format="names"
        )
        assert result == []

    def test_get_filtered_tools_unsupported_format_raises_error(self):
        """Test that unsupported format raises ValueError."""
        with pytest.raises(ValueError, match="Unsupported format"):
            self.tool_manager.get_filtered_tools(
                tool_filter=["tool_0"], format="unsupported_format"
            )


@pytest.mark.unit
@pytest.mark.core
class TestKwargsUtilsToolFiltering:
    """Test kwargs_utils integration for tool filtering."""

    def test_build_execution_kwargs_includes_selected_tools(self):
        """Test build_execution_kwargs includes selected_tools from request."""
        # Create a mock request with selected_tools
        request = Mock()
        request.selected_tools = ["tool_1", "tool_2"]
        request.stream = True
        request.verbose = False
        request.conversation_history = []
        request.max_turns = 5

        kwargs = build_execution_kwargs(
            request,
            include_ids=False,
            include_llm_overrides=False,
            include_capabilities=False
        )

        assert "selected_tools" in kwargs
        assert kwargs["selected_tools"] == ["tool_1", "tool_2"]

    def test_build_execution_kwargs_with_none_selected_tools(self):
        """Test build_execution_kwargs handles None selected_tools correctly."""
        request = Mock()
        request.selected_tools = None
        request.stream = True
        request.verbose = False
        request.conversation_history = []
        request.max_turns = 5

        kwargs = build_execution_kwargs(
            request,
            include_ids=False,
            include_llm_overrides=False,
            include_capabilities=False
        )

        # selected_tools should not be in kwargs when None
        assert "selected_tools" not in kwargs

    def test_build_execution_kwargs_missing_selected_tools_attribute(self):
        """Test build_execution_kwargs when request has no selected_tools attribute."""
        request = Mock()
        # Don't set selected_tools attribute
        request.stream = True
        request.verbose = False
        request.conversation_history = []
        request.max_turns = 5

        # Remove selected_tools if Mock added it automatically
        if hasattr(request, 'selected_tools'):
            delattr(request, 'selected_tools')

        kwargs = build_execution_kwargs(
            request,
            include_ids=False,
            include_llm_overrides=False,
            include_capabilities=False
        )

        # selected_tools should not be in kwargs when attribute doesn't exist
        assert "selected_tools" not in kwargs


@pytest.mark.unit
@pytest.mark.core
class TestBaseAgentRequestModel:
    """Test BaseAgentRequest model includes selected_tools field."""

    def test_base_agent_request_accepts_selected_tools(self):
        """Test BaseAgentRequest model accepts selected_tools field."""
        request_data = {
            "message": "Test message",
            "conversation_id": "conv-123",
            "message_id": "msg-123",
            "selected_tools": ["tool_1", "tool_2"]
        }

        request = BaseAgentRequest(**request_data)
        assert request.selected_tools == ["tool_1", "tool_2"]

    def test_base_agent_request_selected_tools_optional(self):
        """Test BaseAgentRequest selected_tools field is optional."""
        request_data = {
            "message": "Test message",
            "conversation_id": "conv-123",
            "message_id": "msg-123"
            # No selected_tools field
        }

        request = BaseAgentRequest(**request_data)
        assert request.selected_tools is None

    def test_base_agent_request_selected_tools_empty_list(self):
        """Test BaseAgentRequest accepts empty list for selected_tools."""
        request_data = {
            "message": "Test message",
            "conversation_id": "conv-123",
            "message_id": "msg-123",
            "selected_tools": []
        }

        request = BaseAgentRequest(**request_data)
        assert request.selected_tools == []

    def test_base_agent_request_selected_tools_validation(self):
        """Test BaseAgentRequest validates selected_tools as list of strings."""
        request_data = {
            "message": "Test message",
            "conversation_id": "conv-123",
            "message_id": "msg-123",
            "selected_tools": ["tool_1", "tool_2", "tool_3"]
        }

        request = BaseAgentRequest(**request_data)
        assert isinstance(request.selected_tools, list)
        assert all(isinstance(tool, str) for tool in request.selected_tools)


@pytest.mark.unit
@pytest.mark.core
class TestToolFilteringInterfaces:
    """Test tool filtering interfaces expected by the app layer."""

    def test_tool_manager_existing_methods_unchanged(self):
        """Test that core ToolManager methods are available."""
        tool_manager = ToolManager("TestAgent")

        # Test that existing methods are still available
        assert hasattr(tool_manager, "list_tools")
        assert hasattr(tool_manager, "get_openai_tools")

        # Test that they return expected types
        assert isinstance(tool_manager.list_tools(), list)
        assert isinstance(tool_manager.get_openai_tools(), list)
        assert isinstance(tool_manager.get_openai_tools(), list)

    def test_base_agent_request_without_selected_tools_field(self):
        """Test BaseAgentRequest works without selected_tools field."""
        # This mimics how existing code creates requests
        request_data = {
            "message": "Test message",
            "conversation_id": "conv-123",
            "message_id": "msg-123",
            "stream": True,
            "verbose": False
        }

        # Should work without selected_tools
        request = BaseAgentRequest(**request_data)
        assert request.message == "Test message"
        assert request.stream is True
        assert request.selected_tools is None  # Default value

    def test_kwargs_utils_without_selected_tools_field(self):
        """Test build_execution_kwargs works with requests without selected_tools."""
        request = Mock()
        request.stream = True
        request.verbose = False
        request.conversation_history = []
        request.max_turns = 5
        request.conversation_id = "conv_test_123"
        request.message_id = "msg_test_456"
        # Simulate old request without selected_tools
        if hasattr(request, 'selected_tools'):
            delattr(request, 'selected_tools')

        # Should not raise exception
        kwargs = build_execution_kwargs(request)
        assert isinstance(kwargs, dict)
        assert "stream" in kwargs