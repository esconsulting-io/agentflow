"""
Sub-Agent JSON Streaming Integration Test Suite

This test suite validates that sub-agent tool calls properly stream
structured JSON data in delta events, matching the behavior of standard tools.

Critical Fix Validation:
- Sub-agents now preserve JSON structure in delta events
- UI can display real-time structured data
- Same behavior as standard tool calls

Test Coverage:
1. ✅ JSON preservation in delta events
2. ✅ SOQL result structure validation
3. ✅ Real-time streaming functionality
4. ✅ End-to-end flow validation
5. ✅ Text-only sub-agent streaming
6. ✅ Standard tool parity
"""

import json

import pytest

# Framework imports
from framework.agents.agent import Agent
from framework.agents.sub_agent import SubAgent
from framework.agents.tool_executor import ToolExecutor
from framework.execution.runtime_context import RuntimeContext
from framework.logging.enhanced_logger import get_logger
from framework.models.executable import Event, EventType, ExecutionContext
from framework.utils.kwargs_utils import build_call_id
from tests.utils.agent_dispatch import execute_agent_sub_agent

logger = get_logger()


@pytest.fixture
def mock_salesforce_response():
    """Mock SOQL response that should be preserved as JSON."""
    return {
        "records": [
            {
                "attributes": {
                    "type": "Account",
                    "url": "/services/data/v57.0/sobjects/Account/001O200000Q4yHzIAJ",
                },
                "Id": "001O200000Q4yHzIAJ",
                "Name": "Smith-Sanders",
            }
        ],
        "totalSize": 1,
        "done": True,
    }


@pytest.fixture
def main_agent():
    """Create a main agent for testing sub-agent integration."""
    agent = Agent(
        name="TestMainAgent",
        description="Test main agent for sub-agent JSON streaming",
        llm_config={"model": "openai/gpt-5.4-mini"},
    )
    return agent


@pytest.fixture
def mock_salesforce_sub_agent(mock_salesforce_response):
    """Create a mock RecordsAgent that returns structured JSON."""

    class MockRecordsAgent(SubAgent):
        def __init__(self):
            super().__init__(
                name="MockRecordsAgent",
                description="Mock Salesforce agent for testing JSON streaming",
                llm_config={"model": "openai/gpt-5.4-mini"},
            )

        async def _do(self, _input: str, context: ExecutionContext, **_kwargs):
            """Mock implementation that yields structured JSON in delta events."""
            # Yield some text first (normal behavior)
            yield Event.delta(
                call_id=context.call_id,
                content="I will query Salesforce for the first account.",
                parent_call_id=context.parent_call_id,
                root_call_id=context.root_call_id,
                metadata=context.metadata,
            )

            # Yield the structured JSON (this is what we're testing!)
            yield Event.delta(
                call_id=context.call_id,
                content=mock_salesforce_response,  # This should be preserved as dict
                parent_call_id=context.parent_call_id,
                root_call_id=context.root_call_id,
                metadata=context.metadata,
            )

            # Yield final formatted text
            yield Event.delta(
                call_id=context.call_id,
                content="The first account is Smith-Sanders (ID: 001O200000Q4yHzIAJ).",
                parent_call_id=context.parent_call_id,
                root_call_id=context.root_call_id,
                metadata=context.metadata,
            )

    return MockRecordsAgent()


class TestSubAgentJSONStreaming:
    """Test suite for sub-agent JSON streaming functionality."""

    @pytest.mark.asyncio
    async def test_json_preservation_in_delta_events(
        self, main_agent, mock_salesforce_sub_agent, mock_salesforce_response
    ):
        """Test that structured JSON is preserved in sub-agent delta events."""
        logger.info("Testing JSON preservation in sub-agent delta events")

        # Register the sub-agent
        main_agent.register_sub_agent(mock_salesforce_sub_agent)

        # Create execution context
        context = ExecutionContext(
            active_model="openai/gpt-5.4-mini",
            call_id=build_call_id("test"),
            parent_call_id=None,
            root_call_id=None,
            stream=True,
            verbose=False,
            conversation_id="test_conversation",
            message_id="test_message",
        )

        # Call the sub-agent
        events = []
        async for event in execute_agent_sub_agent(
            main_agent,
            agent_name="MockRecordsAgent",
            message="Get the first account",
            context=context,
            request_context=RuntimeContext(
                memory_enabled=True,
                runtime_prompt_blocks={
                    "salesforce_defaults": (
                        "<salesforce_defaults>\naccounts.revenueKey: AnnualRevenue\n</salesforce_defaults>"
                    )
                },
            ),
        ):
            events.append(event)

        # Validate events
        assert len(events) > 0, "No events received from sub-agent"

        # Find the JSON delta event
        json_delta_events = [
            event
            for event in events
            if (event.type == EventType.DELTA and isinstance(event.content, dict) and "records" in event.content)
        ]

        assert len(json_delta_events) > 0, "No JSON delta events found - fix not working!"

        # Validate the JSON structure is preserved
        json_event = json_delta_events[0]
        structured_data = json_event.content

        assert isinstance(structured_data, dict), "Content should be dict, not string"
        assert structured_data == mock_salesforce_response, "JSON structure not preserved"
        assert "records" in structured_data, "Missing records key"
        assert structured_data["totalSize"] == 1, "Missing totalSize"
        assert structured_data["done"] is True, "Missing done flag"

        logger.info("✅ JSON preservation test passed")

    @pytest.mark.asyncio
    async def test_soql_result_structure_validation(
        self, main_agent, mock_salesforce_sub_agent, mock_salesforce_response
    ):
        """Test that SOQL result structure is properly maintained."""
        logger.info("Testing SOQL result structure validation")

        main_agent.register_sub_agent(mock_salesforce_sub_agent)

        context = ExecutionContext(
            active_model="openai/gpt-5.4-mini",
            call_id=build_call_id("soql_test"),
            parent_call_id=None,
            root_call_id=None,
            stream=True,
            verbose=False,
            conversation_id="soql_test",
            message_id="soql_test",
        )

        # Collect all events
        events = []
        async for event in execute_agent_sub_agent(
            main_agent, agent_name="MockRecordsAgent", message="SELECT Id, Name FROM Account LIMIT 1", context=context
        ):
            events.append(event)

        # Find and validate SOQL structure
        soql_events = [
            event
            for event in events
            if (event.type == EventType.DELTA and isinstance(event.content, dict) and "records" in event.content)
        ]

        assert len(soql_events) > 0, "No SOQL result events found"

        soql_data = soql_events[0].content
        records = soql_data.get("records", [])

        assert len(records) > 0, "No records in SOQL result"

        first_record = records[0]
        assert "Id" in first_record, "Missing Id field"
        assert "Name" in first_record, "Missing Name field"
        assert "attributes" in first_record, "Missing attributes"

        logger.info("✅ SOQL structure validation passed")

    @pytest.mark.asyncio
    async def test_mixed_content_streaming(self, main_agent, mock_salesforce_sub_agent):
        """Test that both JSON and text content stream properly."""
        logger.info("Testing mixed content streaming")

        main_agent.register_sub_agent(mock_salesforce_sub_agent)

        context = ExecutionContext(
            active_model="openai/gpt-5.4-mini",
            call_id=build_call_id("mixed_test"),
            parent_call_id=None,
            root_call_id=None,
            stream=True,
            verbose=False,
            conversation_id="mixed_test",
            message_id="mixed_test",
        )

        events = []
        async for event in execute_agent_sub_agent(
            main_agent, agent_name="MockRecordsAgent", message="Get account data", context=context
        ):
            events.append(event)

        # Categorize events
        text_deltas = [e for e in events if e.type == EventType.DELTA and isinstance(e.content, str)]
        json_deltas = [e for e in events if e.type == EventType.DELTA and isinstance(e.content, dict)]

        assert len(text_deltas) > 0, "No text delta events found"
        assert len(json_deltas) > 0, "No JSON delta events found"

        # Validate text events contain expected content
        text_content = "".join(e.content for e in text_deltas)
        assert "Salesforce" in text_content, "Expected text content missing"

        # Validate JSON events contain structured data
        assert any("records" in e.content for e in json_deltas), "No SOQL records found"

        logger.info("✅ Mixed content streaming test passed")

    @pytest.mark.asyncio
    async def test_text_only_sub_agent_streaming(self, main_agent, mock_salesforce_response):
        """Test that text-only sub-agents still work correctly."""
        logger.info("Testing text-only sub-agent streaming")

        class TextOnlySubAgent(SubAgent):
            def __init__(self):
                super().__init__(
                    name="TextOnlyAgent",
                    description="Text only sub-agent",
                    llm_config={"model": "openai/gpt-5.4-mini"},
                )

            async def _do(self, _input: str, context: ExecutionContext, **_kwargs):
                yield Event.delta(
                    call_id=context.call_id,
                    content="This is text only content.",
                    parent_call_id=context.parent_call_id,
                    root_call_id=context.root_call_id,
                    metadata=context.metadata,
                )

        text_agent = TextOnlySubAgent()
        main_agent.register_sub_agent(text_agent)

        context = ExecutionContext(
            active_model="openai/gpt-5.4-mini",
            call_id=build_call_id("compat_test"),
            parent_call_id=None,
            root_call_id=None,
            stream=True,
            verbose=False,
            conversation_id="compat_test",
            message_id="compat_test",
        )

        events = []
        async for event in execute_agent_sub_agent(
            main_agent, agent_name="TextOnlyAgent", message="Get text response", context=context
        ):
            events.append(event)

        # Should only have text events
        text_events = [e for e in events if e.type == EventType.DELTA and isinstance(e.content, str)]
        json_events = [e for e in events if e.type == EventType.DELTA and isinstance(e.content, dict)]

        assert len(text_events) > 0, "Text events should still work"
        assert len(json_events) == 0, "Should not have JSON events for text-only agent"

        logger.info("✅ Text-only sub-agent streaming test passed")

    @pytest.mark.asyncio
    async def test_tool_call_integration(self, main_agent, mock_salesforce_sub_agent, mock_salesforce_response):
        """Test sub-agent called as tool preserves JSON structure."""
        logger.info("Testing sub-agent tool call integration")

        # Register sub-agent (this also registers it as a tool)
        main_agent.register_sub_agent(mock_salesforce_sub_agent)

        # Verify sub-agent is available as tool
        assert "MockRecordsAgent" in main_agent.sub_agents, "Sub-agent not registered"

        # Create mock tool call data
        tool_calls = [
            {
                "id": "test_tool_call_123",
                "type": "function",
                "function": {
                    "name": "MockRecordsAgent",
                    "arguments": json.dumps({"message": "Get first account", "blocking": True}),
                },
            }
        ]

        context = ExecutionContext(
            active_model="openai/gpt-5.4-mini",
            call_id=build_call_id("tool_test"),
            parent_call_id=None,
            root_call_id=None,
            stream=True,
            verbose=True,
            conversation_id=None,
            message_id="tool_test",
            conversation_history=[],
        )

        # Execute tool calls and collect events
        events = []
        executor = ToolExecutor(
            tool_manager=main_agent.tool_manager,
            memory_manager=main_agent.memory_manager,
            agent_name=main_agent.name,
        )
        async for event in executor.execute(
            tool_calls=tool_calls,
            context=context,
            content="",
        ):
            events.append(event)

        # Find JSON events in the tool execution
        json_events = [
            event
            for event in events
            if (event.type == EventType.DELTA and isinstance(event.content, dict) and "records" in event.content)
        ]

        assert len(json_events) > 0, "Tool call should preserve JSON structure"

        json_data = json_events[0].content
        assert json_data == mock_salesforce_response, "JSON structure not preserved in tool call"

        logger.info("✅ Tool call integration test passed")


# Integration test markers
pytestmark = [pytest.mark.integration, pytest.mark.sub_agents, pytest.mark.streaming]
