"""
Unit tests for tool filtering functionality.

Tests the core tool filtering logic in isolation without dependencies on
external services or databases.
"""

from unittest.mock import Mock

from pydantic import ValidationError
import pytest

from app.endpoints.shared import BaseAgentRequest
from framework.agent_request_options import AGENT_REQUEST_REASONING_EFFORT_VALUES
from framework.agents.agent import Agent
from framework.execution.runtime_context import RuntimeContext
from framework.llm.model_registry import get_model_spec, get_supported_model_ids
from framework.models.enums import ExecutionType
from framework.tools.tool import Tool
from framework.tools.tool_manager import ToolManager
from framework.utils.kwargs_utils import build_execution_kwargs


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
            mock_tool.role = ExecutionType.TOOL
            mock_tool.label = None
            mock_tool.tags = ["test"]
            mock_tool.group = "test_group"
            mock_tool.icon = None
            mock_tool.icon_variant = None
            mock_tool.icon_color = None
            mock_tool.animation_type = None
            mock_tool.runtime_visibility = "always"
            tool_definition = {
                "type": "function",
                "function": {
                    "name": f"tool_{i}",
                    "description": f"Test tool {i}",
                    "parameters": {"type": "object", "properties": {}},
                },
            }
            # Mirror the fast-path cached-schema surface used by ToolManager
            # for built-in Tool/SubAgent entries.
            mock_tool._tool_definition = tool_definition
            mock_tool.get_tool_definition.return_value = tool_definition
            self.mock_tools.append(mock_tool)
            self.tool_manager.register_tool(mock_tool)

    def test_get_filtered_tools_with_none_returns_all(self):
        """Test that None filter returns all tools."""
        result = self.tool_manager.get_filtered_tools(tool_filter=None, format="names")
        expected = ["tool_0", "tool_1", "tool_2"]
        assert result == expected

    def test_get_filtered_tools_by_name(self):
        """Test filtering tools by name."""
        result = self.tool_manager.get_filtered_tools(tool_filter=["tool_0", "tool_2"], format="names")
        expected = ["tool_0", "tool_2"]
        assert set(result) == set(expected)

    def test_get_filtered_tools_by_id(self):
        """Test filtering tools by ID."""
        result = self.tool_manager.get_filtered_tools(tool_filter=["tool-id-0", "tool-id-2"], format="names")
        expected = ["tool_0", "tool_2"]
        assert set(result) == set(expected)

    def test_get_filtered_tools_mixed_name_and_id(self):
        """Test filtering tools by both name and ID."""
        result = self.tool_manager.get_filtered_tools(tool_filter=["tool_0", "tool-id-2"], format="names")
        expected = ["tool_0", "tool_2"]
        assert set(result) == set(expected)

    def test_get_filtered_tools_invalid_filter(self):
        """Test filtering with nonexistent tool returns empty list."""
        result = self.tool_manager.get_filtered_tools(tool_filter=["nonexistent_tool"], format="names")
        assert result == []

    def test_unresolved_tool_filter_entries_returns_unknown_names_once(self):
        result = self.tool_manager.unresolved_tool_filter_entries(
            ["tool_0", "tool-id-1", "missing_tool", "missing_tool", "all"]
        )

        assert result == ["missing_tool", "all"]

    def test_get_filtered_tools_openai_format(self):
        """Test filtering tools returns correct OpenAI format."""
        result = self.tool_manager.get_filtered_tools(tool_filter=["tool_0"], format="openai")
        assert len(result) == 1
        assert result[0]["type"] == "function"
        assert result[0]["function"]["name"] == "tool_0"

    def test_get_filtered_tools_internal_format(self):
        """Test filtering tools returns correct internal format."""
        result = self.tool_manager.get_filtered_tools(tool_filter=["tool_0"], format="internal")
        assert len(result) == 1
        assert result[0]["name"] == "tool_0"
        assert result[0]["id"] == "tool-id-0"

    def test_get_filtered_tools_api_format(self):
        """Test filtering tools returns correct API format."""
        result = self.tool_manager.get_filtered_tools(tool_filter=["tool_0"], format="api")
        assert len(result) == 1
        assert result[0]["name"] == "tool_0"
        assert result[0]["id"] == "tool-id-0"
        assert "parameters" in result[0]

    def test_get_filtered_tools_objects_format(self):
        """Test filtering tools returns correct objects format."""
        result = self.tool_manager.get_filtered_tools(tool_filter=["tool_0"], format="objects")
        assert len(result) == 1
        assert result[0].name == "tool_0"

    def test_get_filtered_tool_definitions(self):
        """Test get_filtered_tool_definitions convenience method."""
        result = self.tool_manager.get_filtered_tool_definitions(tool_filter=["tool_0"])
        assert len(result) == 1
        assert result[0]["type"] == "function"
        assert result[0]["function"]["name"] == "tool_0"

    def test_get_filtered_tools_empty_filter(self):
        """Test filtering with empty list returns no tools."""
        result = self.tool_manager.get_filtered_tools(tool_filter=[], format="names")
        assert result == []

    def test_get_filtered_tools_unsupported_format_raises_error(self):
        """Test that unsupported format raises ValueError."""
        with pytest.raises(ValueError, match="Unsupported format"):
            self.tool_manager.get_filtered_tools(tool_filter=["tool_0"], format="unsupported_format")


@pytest.mark.unit
@pytest.mark.core
class TestAgentSelectedToolResolution:
    """Test Agent selected-tool filters resolve to runtime tool names."""

    def setup_method(self):
        self.agent = Agent(
            name="TestAgent",
            description="Test agent",
            enable_planning=False,
            enable_reflection=False,
        )
        self.agent._register_agent_specific_tools = Mock()
        for name, tool_id in (
            ("search_web", "search-web-123"),
            ("send_slack_message", "send-slack-456"),
            ("list_tasks", "list-tasks-789"),
        ):
            self._register_tool(name, tool_id)

    def _register_tool(self, name: str, tool_id: str, *, runtime_visibility: str = "always") -> None:
        mock_tool = Mock(spec=Tool)
        mock_tool.name = name
        mock_tool.id = tool_id
        mock_tool.description = f"{name} test tool"
        mock_tool.input_schema_openai = {"type": "object", "properties": {}}
        mock_tool.role = ExecutionType.TOOL
        mock_tool.label = None
        mock_tool.tags = ["test"]
        mock_tool.group = "test_group"
        mock_tool.icon = None
        mock_tool.icon_variant = None
        mock_tool.icon_color = None
        mock_tool.animation_type = None
        mock_tool.runtime_visibility = runtime_visibility
        tool_definition = {
            "type": "function",
            "function": {
                "name": name,
                "description": mock_tool.description,
                "parameters": {"type": "object", "properties": {}},
            },
        }
        mock_tool._tool_definition = tool_definition
        mock_tool.get_tool_definition.return_value = tool_definition
        self.agent.tool_manager.register_tool(mock_tool)

    def _register_goal_mode_tool(self) -> None:
        self._register_tool("request_goal_continuation", "goal-tool-123", runtime_visibility="goal_mode")

    def test_goal_mode_tools_hidden_without_goal_runtime_context(self):
        self._register_goal_mode_tool()

        tools = self.agent._resolve_selected_tool_definitions(None)

        assert self.agent._tool_names_from_definitions(tools) == {
            "search_web",
            "send_slack_message",
            "list_tasks",
        }

    def test_goal_mode_tools_visible_with_goal_runtime_context(self):
        self._register_goal_mode_tool()

        tools = self.agent._resolve_selected_tool_definitions(
            None,
            request_context=RuntimeContext(goal_mode_active=True),
        )

        assert "request_goal_continuation" in self.agent._tool_names_from_definitions(tools)

    def test_resolves_selected_tool_ids_to_runtime_names(self):
        resolved_names = self.agent.resolve_selected_tool_names(["send-slack-456", "list_tasks"])

        assert resolved_names == {"send_slack_message", "list_tasks"}

    def test_planning_selection_includes_update_plan_pair(self):
        self._register_tool("planning", "planning-tool-id")
        self._register_tool("update_plan", "update-plan-tool-id")

        resolved_names = self.agent.resolve_selected_tool_names(["planning"])

        assert resolved_names == {"planning", "update_plan"}

    def test_planning_selection_by_id_includes_update_plan_pair(self):
        self._register_tool("planning", "planning-tool-id")
        self._register_tool("update_plan", "update-plan-tool-id")

        resolved_names = self.agent.resolve_selected_tool_names(["planning-tool-id"])

        assert resolved_names == {"planning", "update_plan"}

    def test_update_plan_selection_does_not_add_planning(self):
        self._register_tool("planning", "planning-tool-id")
        self._register_tool("update_plan", "update-plan-tool-id")

        resolved_names = self.agent.resolve_selected_tool_names(["update_plan"])

        assert resolved_names == {"update_plan"}

    def test_rejects_unknown_selected_tool_entries(self):
        with pytest.raises(ValueError, match="Unknown selected_tools entries for agent 'TestAgent': missing-tool"):
            self.agent.resolve_selected_tool_names(["send-slack-456", "missing-tool"])

    def test_selected_tools_does_not_support_all_sentinel(self):
        with pytest.raises(ValueError, match="Unknown selected_tools entries for agent 'TestAgent': all"):
            self.agent.resolve_selected_tool_names(["all"])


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

        kwargs = build_execution_kwargs(request, include_llm_overrides=False, include_capabilities=False)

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

        kwargs = build_execution_kwargs(request, include_llm_overrides=False, include_capabilities=False)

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
        if hasattr(request, "selected_tools"):
            delattr(request, "selected_tools")

        kwargs = build_execution_kwargs(request, include_llm_overrides=False, include_capabilities=False)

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
            "selected_tools": ["tool_1", "tool_2"],
        }

        request = BaseAgentRequest(**request_data)
        assert request.selected_tools == ["tool_1", "tool_2"]

    def test_base_agent_request_selected_tools_optional(self):
        """Test BaseAgentRequest selected_tools field is optional."""
        request_data = {
            "message": "Test message",
            "conversation_id": "conv-123",
            "message_id": "msg-123",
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
            "selected_tools": [],
        }

        request = BaseAgentRequest(**request_data)
        assert request.selected_tools == []

    def test_base_agent_request_accepts_tool_approval_policies(self):
        request = BaseAgentRequest(
            message="Test message",
            conversation_id="conv-123",
            message_id="msg-123",
            tool_approval_policies={
                "always": {"tool_names": ["send_slack_message"]},
                "never": {"tool_names": ["send_slack_dm"]},
            },
        )

        assert request.tool_approval_policies is not None
        assert request.tool_approval_policies.always.tool_names == ["send_slack_message"]
        assert request.tool_approval_policies.never.tool_names == ["send_slack_dm"]

    def test_base_agent_request_accepts_global_tool_approval_policy(self):
        request = BaseAgentRequest(
            message="Test message",
            conversation_id="conv-123",
            message_id="msg-123",
            tool_approval_policies="never",
        )

        assert request.tool_approval_policies == "never"

    def test_base_agent_request_rejects_empty_tool_approval_policy_object(self):
        with pytest.raises(ValidationError):
            BaseAgentRequest(
                message="Test message",
                conversation_id="conv-123",
                message_id="msg-123",
                tool_approval_policies={},
            )

    def test_base_agent_request_requires_tool_names_for_policy_bucket(self):
        with pytest.raises(ValidationError):
            BaseAgentRequest(
                message="Test message",
                conversation_id="conv-123",
                message_id="msg-123",
                tool_approval_policies={"never": {}},
            )

    def test_base_agent_request_rejects_empty_tool_names_for_policy_bucket(self):
        with pytest.raises(ValidationError):
            BaseAgentRequest(
                message="Test message",
                conversation_id="conv-123",
                message_id="msg-123",
                tool_approval_policies={"never": {"tool_names": []}},
            )

    def test_base_agent_request_selected_tools_validation(self):
        """Test BaseAgentRequest validates selected_tools as list of strings."""
        request_data = {
            "message": "Test message",
            "conversation_id": "conv-123",
            "message_id": "msg-123",
            "selected_tools": ["tool_1", "tool_2", "tool_3"],
        }

        request = BaseAgentRequest(**request_data)
        assert isinstance(request.selected_tools, list)
        assert all(isinstance(tool, str) for tool in request.selected_tools)

    def test_base_agent_request_rejects_policy_for_disabled_selected_tool(self):
        with pytest.raises(ValidationError, match="not enabled by 'selected_tools'"):
            BaseAgentRequest(
                message="Test message",
                conversation_id="conv-123",
                message_id="msg-123",
                selected_tools=[],
                tool_approval_policies={"never": {"tool_names": ["tool_2"]}},
            )

    def test_base_agent_request_allows_policy_names_when_selected_tools_may_be_ids(self):
        request = BaseAgentRequest(
            message="Test message",
            conversation_id="conv-123",
            message_id="msg-123",
            selected_tools=["tool-id-1"],
            tool_approval_policies={"never": {"tool_names": ["tool_2"]}},
        )

        assert request.tool_approval_policies is not None

    def test_base_agent_request_rejects_unknown_reasoning_overrides(self):
        with pytest.raises(ValidationError, match="reasoning_effort"):
            BaseAgentRequest(
                message="Test message",
                conversation_id="conv-123",
                message_id="msg-123",
                reasoning_effort="turbo",
            )

        with pytest.raises(ValidationError, match="reasoning_summary"):
            BaseAgentRequest(
                message="Test message",
                conversation_id="conv-123",
                message_id="msg-123",
                reasoning_summary="verbose",
            )

    def test_base_agent_request_accepts_response_preference_overrides(self):
        request = BaseAgentRequest(
            message="Test message",
            conversation_id="conv-123",
            message_id="msg-123",
            voice="friendly",
            style="step-by-step",
            reasoning_effort="low",
            verbosity="low",
        )

        assert request.voice == "friendly"
        assert request.style == "step-by-step"
        assert request.reasoning_effort == "low"
        assert request.verbosity == "low"

    def test_base_agent_request_accepts_every_registry_declared_effort(self):
        # Every effort a registry spec declares (including "max") must pass
        # the request allowlist, or the /models endpoint advertises values
        # the chat endpoint rejects.
        declared = {
            effort
            for model_id in get_supported_model_ids()
            for spec in [get_model_spec(model_id)]
            if spec is not None and spec.supported_reasoning_efforts is not None
            for effort in spec.supported_reasoning_efforts
        }
        assert "max" in declared
        assert declared <= AGENT_REQUEST_REASONING_EFFORT_VALUES

        request = BaseAgentRequest(
            message="Test message",
            conversation_id="conv-123",
            message_id="msg-123",
            reasoning_effort="max",
        )
        assert request.reasoning_effort == "max"

    def test_base_agent_request_rejects_unknown_response_preference(self):
        for overrides in (
            {"voice": "pirate"},
            {"style": "flowery"},
            {"reasoning_effort": "turbo"},
        ):
            with pytest.raises(ValidationError):
                BaseAgentRequest(
                    message="Test message",
                    conversation_id="conv-123",
                    message_id="msg-123",
                    **overrides,
                )

    def test_base_agent_request_rejects_non_finite_session_context(self):
        with pytest.raises(ValidationError, match="session_context"):
            BaseAgentRequest(
                message="Test message",
                conversation_id="conv-123",
                message_id="msg-123",
                session_context={"score": float("nan")},
            )


@pytest.mark.unit
@pytest.mark.core
class TestToolFilteringInterfaces:
    """Test tool filtering interfaces expected by the app layer."""

    def test_base_agent_request_without_selected_tools_field(self):
        """Test BaseAgentRequest works without selected_tools field."""
        # This mimics how existing code creates requests
        request_data = {
            "message": "Test message",
            "conversation_id": "conv-123",
            "message_id": "msg-123",
            "stream": True,
            "verbose": False,
        }

        # Should work without selected_tools
        request = BaseAgentRequest(**request_data)
        assert request.message == "Test message"
        assert request.stream is True
        assert request.selected_tools is None  # Default value
