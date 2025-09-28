"""
Integration tests for tool selection workflow.

Tests the complete flow from API request to agent execution with tool filtering.
"""

import asyncio
import pytest
from unittest.mock import Mock, patch, AsyncMock
from typing import AsyncIterator

from app.endpoints.shared import BaseAgentRequest
from framework.agents.agent import Agent
from framework.tools.tool_manager import ToolManager
from framework.tools.tool import Tool
from framework.models.executable import Event, EventType, ExecutionContext
from tests.utils.real_data_factory import RealTestDataFactory


@pytest.mark.integration
@pytest.mark.api
class TestToolSelectionWorkflow:
    """Test end-to-end tool selection workflow."""

    def setup_method(self):
        """Set up test fixtures."""
        self.factory = RealTestDataFactory()

        # Create realistic test agent
        self.agent = Agent(
            name="TestAgent",
            description="Test agent for tool selection",
            system_prompt="You are a test agent",
            llm_config={
                "model": "gpt-4",
                "temperature": 0.7,
                "max_tokens": 1000
            }
        )

        # Create mock tools with realistic data
        self.tool_data = [
            {
                "name": "search_web",
                "id": "search-web-123",
                "description": "Search the web for information"
            },
            {
                "name": "analyze_data",
                "id": "analyze-data-456",
                "description": "Analyze structured data"
            },
            {
                "name": "send_email",
                "id": "send-email-789",
                "description": "Send email notifications"
            }
        ]

        self.mock_tools = []
        for tool_info in self.tool_data:
            mock_tool = Mock(spec=Tool)
            mock_tool.name = tool_info["name"]
            mock_tool.id = tool_info["id"]
            mock_tool.description = tool_info["description"]
            mock_tool.input_schema_openai = {"type": "object", "properties": {}}
            mock_tool.role = "tool"
            mock_tool.tags = ["test"]
            mock_tool.group = "test_group"
            mock_tool.icon = None
            mock_tool.args_schema = None  # Fix missing attribute
            mock_tool.get_tool_definition.return_value = {
                "type": "function",
                "function": {
                    "name": tool_info["name"],
                    "description": tool_info["description"],
                    "parameters": {"type": "object", "properties": {}}
                }
            }
            self.mock_tools.append(mock_tool)
            self.agent.tool_manager.register_tool(mock_tool)

    @pytest.mark.asyncio
    async def test_agent_uses_filtered_tools_only(self):
        """Test that agent execution uses only selected tools."""
        # Create execution context
        context = ExecutionContext(
            call_id=self.factory.create_unique_id("call"),
            conversation_id=self.factory.create_unique_id("conv"),
            message_id=self.factory.create_unique_id("msg"),
            conversation_history=[]
        )

        # Mock LLM service to avoid actual API calls
        with patch('framework.agents.agent.LLMServiceManager') as mock_llm_manager:
            mock_llm_service = AsyncMock()
            mock_llm_manager.get_service.return_value = mock_llm_service

            # Mock chat response with tool calls
            async def mock_chat(*args, **kwargs):
                # Verify that only selected tools were passed
                tools = kwargs.get('tools', [])
                tool_names = [tool['function']['name'] for tool in tools]

                # Should only have search_web and analyze_data
                assert len(tools) == 2
                assert "search_web" in tool_names
                assert "analyze_data" in tool_names
                assert "send_email" not in tool_names

                # Return mock response
                yield Event.delta(
                    call_id=context.call_id,
                    content="I'll help you with that using the available tools.",
                    parent_call_id=context.parent_call_id,
                    root_call_id=context.root_call_id
                )

            mock_llm_service.chat.side_effect = mock_chat

            # Execute with selected tools
            selected_tools = ["search_web", "analyze_data"]
            events = []

            async for event in self.agent._do(
                input="Help me search and analyze some data",
                context=context,
                selected_tools=selected_tools
            ):
                events.append(event)
                # Break after first event to avoid long execution
                break

            # Verify execution completed
            assert len(events) > 0
            mock_llm_service.chat.assert_called_once()

    @pytest.mark.asyncio
    async def test_agent_uses_all_tools_when_none_selected(self):
        """Test that agent uses all tools when selected_tools is None."""
        context = ExecutionContext(
            call_id=self.factory.create_unique_id("call"),
            conversation_id=self.factory.create_unique_id("conv"),
            message_id=self.factory.create_unique_id("msg"),
            conversation_history=[]
        )

        with patch('framework.agents.agent.LLMServiceManager') as mock_llm_manager:
            mock_llm_service = AsyncMock()
            mock_llm_manager.get_service.return_value = mock_llm_service

            async def mock_chat(*args, **kwargs):
                # Verify that all tools were passed
                tools = kwargs.get('tools', [])
                tool_names = [tool['function']['name'] for tool in tools]

                # Should have all 3 tools
                assert len(tools) == 3
                assert "search_web" in tool_names
                assert "analyze_data" in tool_names
                assert "send_email" in tool_names

                yield Event.delta(
                    call_id=context.call_id,
                    content="I have access to all tools.",
                    parent_call_id=context.parent_call_id,
                    root_call_id=context.root_call_id
                )

            mock_llm_service.chat.side_effect = mock_chat

            # Execute without selected tools (None means all tools)
            events = []

            async for event in self.agent._do(
                input="Help me with anything",
                context=context,
                selected_tools=None  # Should use all tools
            ):
                events.append(event)
                break

            assert len(events) > 0
            mock_llm_service.chat.assert_called_once()

    @pytest.mark.asyncio
    async def test_agent_handles_empty_tool_selection(self):
        """Test that agent handles empty tool selection gracefully."""
        context = ExecutionContext(
            call_id=self.factory.create_unique_id("call"),
            conversation_id=self.factory.create_unique_id("conv"),
            message_id=self.factory.create_unique_id("msg"),
            conversation_history=[]
        )

        with patch('framework.agents.agent.LLMServiceManager') as mock_llm_manager:
            mock_llm_service = AsyncMock()
            mock_llm_manager.get_service.return_value = mock_llm_service

            async def mock_chat(*args, **kwargs):
                # Verify that no tools were passed
                tools = kwargs.get('tools', [])
                assert len(tools) == 0

                yield Event.delta(
                    call_id=context.call_id,
                    content="I don't have access to any tools.",
                    parent_call_id=context.parent_call_id,
                    root_call_id=context.root_call_id
                )

            mock_llm_service.chat.side_effect = mock_chat

            # Execute with empty tool selection
            events = []

            async for event in self.agent._do(
                input="Help me",
                context=context,
                selected_tools=[]  # Empty list means no tools
            ):
                events.append(event)
                break

            assert len(events) > 0
            mock_llm_service.chat.assert_called_once()

    @pytest.mark.asyncio
    async def test_agent_filters_by_tool_id(self):
        """Test that agent can filter tools by ID as well as name."""
        context = ExecutionContext(
            call_id=self.factory.create_unique_id("call"),
            conversation_id=self.factory.create_unique_id("conv"),
            message_id=self.factory.create_unique_id("msg"),
            conversation_history=[]
        )

        with patch('framework.agents.agent.LLMServiceManager') as mock_llm_manager:
            mock_llm_service = AsyncMock()
            mock_llm_manager.get_service.return_value = mock_llm_service

            async def mock_chat(*args, **kwargs):
                tools = kwargs.get('tools', [])
                tool_names = [tool['function']['name'] for tool in tools]

                # Should only have search_web (selected by ID)
                assert len(tools) == 1
                assert "search_web" in tool_names

                yield Event.delta(
                    call_id=context.call_id,
                    content="Using search tool.",
                    parent_call_id=context.parent_call_id,
                    root_call_id=context.root_call_id
                )

            mock_llm_service.chat.side_effect = mock_chat

            # Select tool by ID instead of name
            selected_tools = ["search-web-123"]  # Tool ID
            events = []

            async for event in self.agent._do(
                input="Search for something",
                context=context,
                selected_tools=selected_tools
            ):
                events.append(event)
                break

            assert len(events) > 0

    @pytest.mark.asyncio
    async def test_agent_ignores_invalid_tool_selections(self):
        """Test that agent ignores invalid tool names/IDs gracefully."""
        context = ExecutionContext(
            call_id=self.factory.create_unique_id("call"),
            conversation_id=self.factory.create_unique_id("conv"),
            message_id=self.factory.create_unique_id("msg"),
            conversation_history=[]
        )

        with patch('framework.agents.agent.LLMServiceManager') as mock_llm_manager:
            mock_llm_service = AsyncMock()
            mock_llm_manager.get_service.return_value = mock_llm_service

            async def mock_chat(*args, **kwargs):
                tools = kwargs.get('tools', [])
                tool_names = [tool['function']['name'] for tool in tools]

                # Should only have search_web (valid tool)
                assert len(tools) == 1
                assert "search_web" in tool_names

                yield Event.delta(
                    call_id=context.call_id,
                    content="Using valid tool only.",
                    parent_call_id=context.parent_call_id,
                    root_call_id=context.root_call_id
                )

            mock_llm_service.chat.side_effect = mock_chat

            # Mix valid and invalid tool selections
            selected_tools = ["search_web", "nonexistent_tool", "another_invalid"]
            events = []

            async for event in self.agent._do(
                input="Help me search",
                context=context,
                selected_tools=selected_tools
            ):
                events.append(event)
                break

            assert len(events) > 0


@pytest.mark.integration
@pytest.mark.api
class TestAPIEndpointToolSelection:
    """Test API endpoint integration with tool selection."""

    def test_base_agent_request_kwargs_integration(self):
        """Test BaseAgentRequest integration with kwargs_utils."""
        from framework.utils.kwargs_utils import build_execution_kwargs

        # Create request with selected tools
        request_data = {
            "message": "Test message",
            "conversation_id": RealTestDataFactory.create_unique_id("conv"),
            "message_id": RealTestDataFactory.create_unique_id("msg"),
            "selected_tools": ["tool_1", "tool_2"],
            "stream": True,
            "verbose": False
        }

        request = BaseAgentRequest(**request_data)
        kwargs = build_execution_kwargs(request)

        # Verify selected_tools is included in kwargs
        assert "selected_tools" in kwargs
        assert kwargs["selected_tools"] == ["tool_1", "tool_2"]

        # Verify other fields are included
        assert kwargs["stream"] is True
        assert kwargs["verbose"] is False

    def test_request_without_selected_tools_backward_compatible(self):
        """Test that requests without selected_tools work unchanged."""
        from framework.utils.kwargs_utils import build_execution_kwargs

        # Create request without selected tools (old style)
        request_data = {
            "message": "Test message",
            "conversation_id": RealTestDataFactory.create_unique_id("conv"),
            "message_id": RealTestDataFactory.create_unique_id("msg"),
            "stream": True,
            "verbose": False
        }

        request = BaseAgentRequest(**request_data)
        kwargs = build_execution_kwargs(request)

        # selected_tools should not be in kwargs when None
        assert "selected_tools" not in kwargs or kwargs["selected_tools"] is None

        # Other fields should work normally
        assert kwargs["stream"] is True
        assert kwargs["verbose"] is False


@pytest.mark.integration
@pytest.mark.real_api
class TestRealToolSelectionScenarios:
    """Test realistic tool selection scenarios with actual AgentFlow patterns."""

    def setup_method(self):
        """Set up realistic test environment."""
        self.factory = RealTestDataFactory()

    @pytest.mark.asyncio
    async def test_mixed_internal_and_external_tool_selection(self):
        """Test selection of both internal and external tools."""
        # Create agent with mixed tool types (mimicking real AgentFlow setup)
        agent = Agent(
            name="MixedToolAgent",
            description="Agent with internal and external tools",
            system_prompt="You have access to various tools",
            llm_config={"model": "gpt-4", "temperature": 0.5}
        )

        # Add mock internal tools
        internal_tools = ["reasoning", "planning", "reflection"]
        external_tools = ["salesforce_query", "snowflake_query", "gmail_send"]

        all_tools = []
        for tool_name in internal_tools + external_tools:
            mock_tool = Mock(spec=Tool)
            mock_tool.name = tool_name
            mock_tool.id = f"{tool_name}-{self.factory.create_unique_id()[:8]}"
            mock_tool.description = f"Mock {tool_name} tool"
            mock_tool.args_schema = None  # Fix missing attribute
            mock_tool.role = "tool"
            mock_tool.tags = ["test"]
            mock_tool.group = "test_group"
            mock_tool.icon = None
            mock_tool.input_schema_openai = {"type": "object", "properties": {}}
            mock_tool.get_tool_definition.return_value = {
                "type": "function",
                "function": {
                    "name": tool_name,
                    "description": f"Mock {tool_name} tool",
                    "parameters": {"type": "object", "properties": {}}
                }
            }
            all_tools.append(mock_tool)
            agent.tool_manager.register_tool(mock_tool)

        # Test selecting only internal tools
        context = ExecutionContext(
            call_id=self.factory.create_unique_id("call"),
            conversation_id=self.factory.create_unique_id("conv"),
            message_id=self.factory.create_unique_id("msg"),
            conversation_history=[]
        )

        with patch('framework.agents.agent.LLMServiceManager') as mock_llm_manager:
            mock_llm_service = AsyncMock()
            mock_llm_manager.get_service.return_value = mock_llm_service

            async def mock_chat(*args, **kwargs):
                tools = kwargs.get('tools', [])
                tool_names = [tool['function']['name'] for tool in tools]

                # Should only have selected internal tools
                assert len(tools) == 2
                assert "reasoning" in tool_names
                assert "planning" in tool_names
                assert all(ext_tool not in tool_names for ext_tool in external_tools)

                yield Event.delta(call_id=context.call_id, content="Using internal tools")

            mock_llm_service.chat.side_effect = mock_chat

            # Select only internal tools
            selected_tools = ["reasoning", "planning"]
            events = []

            async for event in agent._do(
                input="Help me think through this problem",
                context=context,
                selected_tools=selected_tools
            ):
                events.append(event)
                break

            assert len(events) > 0

    def test_tool_selection_with_realistic_request_data(self):
        """Test tool selection with realistic request patterns from frontend."""
        # Simulate realistic frontend request
        request_data = {
            "message": "Search for recent opportunities in Salesforce and analyze the data",
            "conversation_id": self.factory.create_unique_id("conv"),
            "message_id": self.factory.create_unique_id("msg"),
            "selected_tools": [
                "SalesforceAgent::search_opportunities",
                "SalesforceAgent::get_account_details",
                "analyze_data",
                "generate_report"
            ],
            "stream": True,
            "verbose": True,
            "enable_retrieval": False,
            "enable_planning": True,
            "enable_reasoning": True,
            "model_override": "gpt-4o"
        }

        # Test request creation and kwargs extraction
        request = BaseAgentRequest(**request_data)
        assert request.selected_tools is not None
        assert len(request.selected_tools) == 4
        assert "SalesforceAgent::search_opportunities" in request.selected_tools

        # Test kwargs building
        from framework.utils.kwargs_utils import build_execution_kwargs
        kwargs = build_execution_kwargs(request)

        assert kwargs["selected_tools"] == request.selected_tools
        assert kwargs["stream"] is True
        assert kwargs["verbose"] is True
        assert kwargs["enable_planning"] is True
        assert kwargs["model_override"] == "gpt-4o"