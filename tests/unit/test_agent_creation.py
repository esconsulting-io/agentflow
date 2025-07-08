"""
Unit tests for agent creation and basic functionality.

These tests focus on agent initialization, configuration, and basic operations
without external dependencies.
"""

import pytest
from framework.testing import TestServiceFactory, TestAssertions
from framework.agents.agent import Agent
import asyncio


class TestAgentCreation:
    """Test agent creation and initialization."""
    
    def test_create_basic_agent(self, mock_services):
        """Test creating a basic agent with default configuration."""
        agent = TestServiceFactory.create_test_agent(name="BasicAgent")
        
        print(f"\n=== Basic Agent Test ===")
        print(f"Agent name: {agent.name}")
        print(f"Planning enabled: {agent.config.enable_planning}")
        print(f"Reasoning enabled: {agent.config.enable_reasoning}")
        print(f"Reflection enabled: {agent.config.enable_reflection}")
        print(f"Retrieval enabled: {agent.config.enable_retrieval}")
        
        assert agent.name == "BasicAgent"
        assert not agent.config.enable_planning
        assert not agent.config.enable_reasoning
        assert not agent.config.enable_reflection
        assert not agent.config.enable_retrieval
    
    def test_create_agent_with_capabilities(self, mock_services):
        """Test creating an agent with specific capabilities enabled."""
        agent = TestServiceFactory.create_test_agent(
            name="CapableAgent",
            enable_planning=True,
            enable_reasoning=True
        )
        
        print(f"\n=== Capable Agent Test ===")
        print(f"Agent name: {agent.name}")
        print(f"Planning enabled: {agent.config.enable_planning}")
        print(f"Reasoning enabled: {agent.config.enable_reasoning}")
        print(f"Reflection enabled: {agent.config.enable_reflection}")
        print(f"Retrieval enabled: {agent.config.enable_retrieval}")
        print(f"Tools registered: {len(agent.get_tools())}")
        
        assert agent.name == "CapableAgent"
        assert agent.config.enable_planning
        assert agent.config.enable_reasoning
        assert not agent.config.enable_reflection
        assert not agent.config.enable_retrieval
    
    def test_agent_tool_registration(self, mock_services):
        """Test registering tools with an agent."""
        agent = TestServiceFactory.create_test_agent(name="ToolAgent")
        
        print(f"\n=== Tool Registration Test ===")
        print(f"Agent name: {agent.name}")
        print(f"Tools count: {len(agent.get_tools())}")
        print(f"Tools: {agent.get_tools()}")
        
        # Should have no tools by default
        assert agent.get_tools() == []
    
    def test_agent_sub_agent_registration(self, mock_services):
        """Test registering sub-agents with an agent."""
        parent_agent = TestServiceFactory.create_test_agent(name="ParentAgent")
        
        print(f"\n=== Sub-Agent Registration Test ===")
        print(f"Parent agent name: {parent_agent.name}")
        print(f"Sub-agents count: {len(parent_agent.get_agents())}")
        print(f"Sub-agents: {parent_agent.get_agents()}")
        
        # Should have no sub-agents by default
        assert parent_agent.get_agents() == []
    
    @pytest.mark.asyncio
    async def test_basic_agent_execution(self, mock_services):
        """Test basic agent execution with mock services."""
        agent = TestServiceFactory.create_test_agent(name="TestAgent")
        
        print(f"\n=== Basic Agent Execution Test ===")
        print(f"Agent name: {agent.name}")
        
        # Collect execution events
        events = []
        async for event in agent.run("Hello!", conversation_id="test_conv", message_id="test_msg"):
            events.append(event)
            print(f"Event: {type(event)} - {getattr(event, 'type', 'N/A')} - {getattr(event, 'content', 'N/A')}")
        
        print(f"Total events collected: {len(events)}")
        
        # Verify we got events
        assert len(events) > 0
        
        # Verify event structure (use event.type)
        TestAssertions.assert_streaming_behavior([
            {"type": getattr(event, "type", getattr(event, "event_type", None)), "content": getattr(event, "content", None)}
            for event in events
        ])
    
    def test_agent_configuration_override(self, mock_services):
        """Test agent creation with configuration overrides."""
        agent = TestServiceFactory.create_test_agent(
            name="ConfigAgent",
            system_prompt="Custom system prompt",
            description="Custom description"
        )
        
        print(f"\n=== Configuration Override Test ===")
        print(f"Agent name: {agent.name}")
        print(f"System prompt contains 'Custom': {'Custom system prompt' in agent.system_prompt}")
        print(f"System prompt length: {len(agent.system_prompt)}")
        
        assert agent.name == "ConfigAgent"
        assert "Custom system prompt" in agent.system_prompt
        # Note: description is stored in config, not directly accessible 

def make_test_tool(name="test_tool", result="TOOL CALLED"):
    async def tool_func(**kwargs):
        yield {"result": result}
    from framework.tools.tool import Tool
    return Tool(func=tool_func, name=name, description="A test tool")

def make_test_sub_agent(name="TestSubAgent", tool=None, tool_name="test_tool", tool_result="TOOL CALLED"):
    from framework.agents.agent import Agent
    agent = Agent(name=name)
    if tool:
        agent.register_tool(tool)
    else:
        agent.register_tool(make_test_tool(name=tool_name, result=tool_result))
    return agent

async def collect_async_gen(gen):
    results = []
    async for item in gen:
        results.append(item)
    return results

class TestAgentIntegration:
    """Production-style integration tests using real LLM service patterns."""
    
    def test_agent_with_tool_integration(self, mock_services):
        """Test agent calling a tool via LLM decision."""
        from framework.testing.test_utils import MockLLMService
        
        # Create a mock LLM that returns tool calls for specific prompts
        mock_llm = MockLLMService()
        mock_llm.intelligent_responses["use test tool"] = lambda tools: mock_llm._create_tool_call_response("test_tool", {}, tools)
        
        # Create agent with the mock LLM
        agent = Agent(name="IntegrationAgent", llm_service=mock_llm)
        
        # Register a test tool
        def test_tool_func(**kwargs):
            return {"result": "TOOL_EXECUTED_SUCCESSFULLY"}
        
        from framework.tools.tool import Tool
        tool = Tool(func=test_tool_func, name="test_tool", description="A test tool for integration testing")
        agent.register_tool(tool)
        
        print(f"\n=== Agent Tool Integration Test ===")
        print(f"Agent name: {agent.name}")
        print(f"Tools registered: {len(agent.get_tools())}")
        
        # Run agent with prompt that should trigger tool call
        events = asyncio.run(collect_async_gen(
            agent.run("Please use test tool", conversation_id="test_conv", message_id="test_msg")
        ))
        
        print(f"Total events: {len(events)}")
        for i, event in enumerate(events):
            print(f"Event {i}: {type(event)} - {getattr(event, 'type', 'N/A')} - {getattr(event, 'content', 'N/A')}")
        
        # Debug: Print events that might contain tool results
        print(f"\n=== Debug: Events with tool results ===")
        for i, event in enumerate(events):
            content = getattr(event, 'content', 'N/A')
            if isinstance(content, dict) and 'result' in content:
                print(f"Event {i} result: {content['result']}")
            elif isinstance(content, str) and ('TOOL' in content or 'SUB_AGENT' in content):
                print(f"Event {i} content: {content}")
        
        # Verify tool was called (check for tool execution in events)
        assert len(events) > 0
        # The mock LLM should have triggered a tool call, and we should see tool-related events
        tool_events = [
            event for event in events 
            if (isinstance(getattr(event, 'content', None), dict) and 
                getattr(event.content, 'result', None) == 'TOOL_EXECUTED_SUCCESSFULLY')
        ]
        assert len(tool_events) > 0, f"Expected tool events, found {len(tool_events)}"
    
    def test_agent_with_sub_agent_integration(self, mock_services):
        """Test agent calling a sub-agent via LLM decision."""
        from framework.testing.test_utils import MockLLMService
        
        # Create mock LLM that returns sub-agent calls for specific prompts
        mock_llm = MockLLMService()
        mock_llm.intelligent_responses["ask sub agent"] = lambda tools: mock_llm._create_tool_call_response("call_sub_agent", {"agent_name": "TestSubAgent"}, tools)
        
        # Create parent agent
        parent_agent = Agent(name="ParentAgent", llm_service=mock_llm)
        
        # Create sub-agent with its own tool
        def sub_agent_tool_func(**kwargs):
            return {"result": "SUB_AGENT_TOOL_EXECUTED"}
        
        from framework.tools.tool import Tool
        sub_tool = Tool(func=sub_agent_tool_func, name="sub_tool", description="A tool for the sub-agent")
        
        sub_agent = Agent(name="TestSubAgent")
        sub_agent.register_tool(sub_tool)
        
        # Register sub-agent with parent
        parent_agent.register_sub_agent(sub_agent)
        
        print(f"\n=== Agent Sub-Agent Integration Test ===")
        print(f"Parent agent: {parent_agent.name}")
        print(f"Sub-agents registered: {len(parent_agent.get_agents())}")
        print(f"Sub-agent tools: {len(sub_agent.get_tools())}")
        
        # Run parent agent with prompt that should trigger sub-agent call
        events = asyncio.run(collect_async_gen(
            parent_agent.run("Please ask sub agent to do something", conversation_id="test_conv", message_id="test_msg")
        ))
        
        print(f"Total events: {len(events)}")
        for i, event in enumerate(events):
            print(f"Event {i}: {type(event)} - {getattr(event, 'type', 'N/A')} - {getattr(event, 'content', 'N/A')}")
        
        # Verify sub-agent was called
        assert len(events) > 0
        # Should see sub-agent related events
        assert any("SUB_AGENT_TOOL_EXECUTED" in str(event) for event in events)
    
    def test_sub_agent_with_tool_integration(self, mock_services):
        """Test sub-agent calling its own tool via LLM decision."""
        from framework.testing.test_utils import MockLLMService
        
        # Create mock LLM for sub-agent that returns tool calls
        mock_llm = MockLLMService()
        mock_llm.intelligent_responses["use sub tool"] = lambda tools: mock_llm._create_tool_call_response("sub_tool", {}, tools)
        
        # Create sub-agent with tool
        sub_agent = Agent(name="SubAgentWithTool", llm_service=mock_llm)
        
        def sub_tool_func(**kwargs):
            return {"result": "SUB_AGENT_TOOL_WORKED"}
        
        from framework.tools.tool import Tool
        sub_tool = Tool(func=sub_tool_func, name="sub_tool", description="A tool for the sub-agent")
        sub_agent.register_tool(sub_tool)
        
        print(f"\n=== Sub-Agent Tool Integration Test ===")
        print(f"Sub-agent: {sub_agent.name}")
        print(f"Sub-agent tools: {len(sub_agent.get_tools())}")
        
        # Run sub-agent directly with prompt that should trigger tool call
        events = asyncio.run(collect_async_gen(
            sub_agent.run("Please use sub tool", conversation_id="test_conv", message_id="test_msg")
        ))
        
        print(f"Total events: {len(events)}")
        for i, event in enumerate(events):
            print(f"Event {i}: {type(event)} - {getattr(event, 'type', 'N/A')} - {getattr(event, 'content', 'N/A')}")
        
        # Verify sub-agent's tool was called
        assert len(events) > 0
        assert any("SUB_AGENT_TOOL_WORKED" in str(event) for event in events)
    
    def test_full_chain_integration(self, mock_services):
        """Test full chain: parent agent -> sub-agent -> tool."""
        from framework.testing.test_utils import MockLLMService
        
        # Create mock LLM for parent that calls sub-agent
        parent_llm = MockLLMService()
        parent_llm.intelligent_responses["ask sub agent"] = lambda tools: parent_llm._create_tool_call_response("call_sub_agent", {"agent_name": "ChainSubAgent"}, tools)
        
        # Create mock LLM for sub-agent that calls tool
        sub_llm = MockLLMService()
        sub_llm.intelligent_responses["use chain tool"] = lambda tools: sub_llm._create_tool_call_response("chain_tool", {}, tools)
        
        # Create parent agent
        parent_agent = Agent(name="ChainParentAgent", llm_service=parent_llm)
        
        # Create sub-agent with tool
        sub_agent = Agent(name="ChainSubAgent", llm_service=sub_llm)
        
        def chain_tool_func(**kwargs):
            return {"result": "FULL_CHAIN_COMPLETED"}
        
        from framework.tools.tool import Tool
        chain_tool = Tool(func=chain_tool_func, name="chain_tool", description="A tool in the chain")
        sub_agent.register_tool(chain_tool)
        
        # Register sub-agent with parent
        parent_agent.register_sub_agent(sub_agent)
        
        print(f"\n=== Full Chain Integration Test ===")
        print(f"Parent: {parent_agent.name}")
        print(f"Sub-agent: {sub_agent.name}")
        print(f"Sub-agent tools: {len(sub_agent.get_tools())}")
        
        # Run parent agent with prompt that should trigger the full chain
        events = asyncio.run(collect_async_gen(
            parent_agent.run("Please ask sub agent to use chain tool", conversation_id="test_conv", message_id="test_msg")
        ))
        
        print(f"Total events: {len(events)}")
        for i, event in enumerate(events):
            print(f"Event {i}: {type(event)} - {getattr(event, 'type', 'N/A')} - {getattr(event, 'content', 'N/A')}")
        
        # Verify the full chain executed
        assert len(events) > 0
        # Should see events from the full chain
        assert any("FULL_CHAIN_COMPLETED" in str(event) for event in events) 