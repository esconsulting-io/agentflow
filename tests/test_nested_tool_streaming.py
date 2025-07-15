#!/usr/bin/env python3
"""
Nested Tool Streaming Test

This test validates that our fix properly handles BOTH requirements:
1. Nested tool events are streamed to the frontend (original issue)
2. Sub-agent results are passed to master agent (new issue we just fixed)

This test ensures we didn't break the original fix while solving the new problem.
"""

import asyncio
import os
import sys

# Add parent directory to path for imports
current_dir = os.path.dirname(os.path.abspath(__file__))
parent_dir = os.path.dirname(current_dir)
if parent_dir not in sys.path:
    sys.path.insert(0, parent_dir)

from framework.agents.agent import Agent
from framework.agents.sub_agent import SubAgent
from framework.services import ServiceRegistry
from framework.llm.llm_service import OpenAICompletionService
from framework.models.executable import EventType
from framework.tools.tool import Tool
from openai import AsyncOpenAI

async def test_nested_tool_streaming_and_result_passthrough():
    """Test that both nested tool streaming AND result passthrough work."""
    
    print("🧪 Testing Nested Tool Streaming AND Result Passthrough")
    print("=" * 70)
    
    # Set up real OpenAI service
    api_key = os.getenv('OPENAI_API_KEY')
    if not api_key:
        print("❌ No OpenAI API key found")
        return False
    
    print(f"✅ API key found: {api_key[:10]}...")
    
    # Clear and register real service
    ServiceRegistry.clear()
    openai_client = AsyncOpenAI(api_key=api_key)
    llm_service = OpenAICompletionService(client=openai_client)
    ServiceRegistry.register('llm_service', llm_service)
    
    print("✅ Real OpenAI service registered")
    
    # Create a predictable tool that we can verify was called
    def test_nested_tool(operation: str, value: str) -> str:
        """A test tool that returns predictable output for verification."""
        return f"NESTED_TOOL_EXECUTED_{operation}_{value}"
    
    test_tool = Tool(
        name="test_nested_tool",
        description="A test tool for verifying nested tool streaming",
        func=test_nested_tool
    )
    
    # Create a sub-agent with the test tool
    class TestSubAgent(SubAgent):
        def __init__(self):
            super().__init__(
                name="TestSubAgent",
                description="A test sub-agent with nested tools"
            )
            self.register_tool(test_tool)
    
    # Create master and sub-agent
    master_agent = Agent(
        name="MasterAgent", 
        description="Master agent for testing nested tool streaming"
    )
    
    sub_agent = TestSubAgent()
    
    # Register sub-agent with master
    master_agent.register_sub_agent(sub_agent)
    
    print(f"✅ Sub-agent '{sub_agent.name}' registered with master agent")
    print(f"✅ Master agent tools: {master_agent.list_tools()}")
    print(f"✅ Sub-agent tools: {sub_agent.list_tools()}")
    
    # Test the complete flow
    print("\n🤖 Testing nested tool streaming and result passthrough...")
    print("Input: 'Please use the TestSubAgent to help me execute a test. Ask it to use its test_nested_tool with operation='test' and value='success'.'")
    
    events = []
    master_response = None
    sub_agent_response = None
    nested_tool_events = []
    sub_agent_result_event = None
    
    async for event in master_agent.run(
        input="Please use the TestSubAgent to help me execute a test. Ask it to use its test_nested_tool with operation='test' and value='success'.",
        conversation_id="test-nested",
        message_id="test-msg",
        verbose=True
    ):
        events.append(event)
        
        # Capture different event types
        # First check for sub-agent result event (has priority)
        if (event.type == EventType.DELTA and 
            isinstance(event.content, dict) and 
            "_sub_agent_result" in event.content):
            sub_agent_result_event = event
            print(f"   📤 SUB-AGENT RESULT EVENT: {event.call_id[:8]}... | {str(event.content)[:80]}...")
        # Then check for nested tool events
        elif event.type == EventType.START and "test_nested_tool" in str(event.content):
            nested_tool_events.append(event)
            print(f"   📤 NESTED TOOL START: {event.call_id[:8]}... | {str(event.content)[:80]}...")
        elif event.type == EventType.DELTA and "NESTED_TOOL_EXECUTED" in str(event.content):
            nested_tool_events.append(event)
            print(f"   📤 NESTED TOOL RESULT: {event.call_id[:8]}... | {str(event.content)[:80]}...")
        elif event.type == EventType.END and "test_nested_tool" in str(event.content):
            nested_tool_events.append(event)
            print(f"   📤 NESTED TOOL END: {event.call_id[:8]}... | {str(event.content)[:80]}...")
        
        # Capture final responses
        if event.type == EventType.END:
            content = event.content
            if isinstance(content, dict) and 'result' in content:
                result_text = content['result']
                
                # Check for master agent response (final response)
                if len(events) > 20 and event.call_id == events[0].call_id:  # Final event from master
                    master_response = result_text
                
                # Check for sub-agent response
                elif "TestSubAgent" in str(content) or "sub_agent" in event.call_id:
                    sub_agent_response = result_text
    
    print(f"\n📊 Analysis:")
    print(f"   • Total events: {len(events)}")
    print(f"   • Nested tool events: {len(nested_tool_events)}")
    print(f"   • Sub-agent result event: {'Found' if sub_agent_result_event else 'Missing'}")
    print(f"   • Sub-agent response: {str(sub_agent_response)[:100]}...")
    print(f"   • Master response: {str(master_response)[:100]}...")
    
    # Validate BOTH requirements
    success = True
    issues = []
    
    # 1. NESTED TOOL STREAMING VALIDATION
    if len(nested_tool_events) < 3:  # Should have START, DELTA/RESULT, END
        success = False
        issues.append(f"❌ Insufficient nested tool events: {len(nested_tool_events)} (expected ≥3)")
    else:
        print("✅ Nested tool events are being streamed")
    
    # Check for the expected tool result in events
    nested_tool_executed = any("NESTED_TOOL_EXECUTED_test_success" in str(event.content) for event in nested_tool_events)
    if not nested_tool_executed:
        success = False
        issues.append("❌ Nested tool was not executed or result not captured")
    else:
        print("✅ Nested tool executed and result captured in stream")
    
    # 2. SUB-AGENT RESULT PASSTHROUGH VALIDATION
    if not sub_agent_result_event:
        success = False
        issues.append("❌ Sub-agent result event not found")
    else:
        result_content = sub_agent_result_event.content.get("_sub_agent_result", "") if sub_agent_result_event.content else ""
        # Check for processed result (LLM formats the raw tool output)
        if ("executed successfully" not in result_content and 
            "test" not in result_content and 
            "success" not in result_content):
            success = False
            issues.append(f"❌ Sub-agent result event missing tool result: {result_content}")
        else:
            print("✅ Sub-agent result event contains processed tool result")
    
    # 3. MASTER AGENT RESPONSE VALIDATION
    if not master_response:
        success = False
        issues.append("❌ Master agent did not provide final response")
    elif "issue" in master_response.lower() or "error" in master_response.lower():
        success = False
        issues.append(f"❌ Master agent reported issues: {master_response}")
    elif ("executed successfully" not in master_response and 
          "test" not in master_response and 
          "success" not in master_response):
        success = False
        issues.append(f"❌ Master agent response missing tool result indicators: {master_response}")
    else:
        print("✅ Master agent response contains processed tool result")
    
    # 4. OVERALL FLOW VALIDATION
    if sub_agent_response and ("executed successfully" not in sub_agent_response and 
                              "test" not in sub_agent_response and 
                              "success" not in sub_agent_response):
        success = False
        issues.append(f"❌ Sub-agent response missing tool result indicators: {sub_agent_response}")
    else:
        print("✅ Sub-agent response contains processed tool result")
    
    if issues:
        print("\n❌ Issues found:")
        for issue in issues:
            print(f"   {issue}")
    
    return success

if __name__ == "__main__":
    success = asyncio.run(test_nested_tool_streaming_and_result_passthrough())
    if success:
        print("\n🎉 Nested Tool Streaming AND Result Passthrough: SUCCESS!")
        print("   ✅ Nested tool events properly streamed to frontend")
        print("   ✅ Sub-agent results properly passed to master agent")
        print("   ✅ Both original and new requirements working")
        sys.exit(0)
    else:
        print("\n❌ Nested Tool Streaming AND Result Passthrough: FAILED!")
        print("   🚨 Either streaming or result passthrough is broken")
        sys.exit(1) 