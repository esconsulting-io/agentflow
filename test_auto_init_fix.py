#!/usr/bin/env python3
"""
Test that agent.run() auto-initializes LLM service without manual access
"""

import os
import sys
import asyncio

# Add current directory to Python path
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

# Load environment variables
try:
    from dotenv import load_dotenv
    load_dotenv()
    print("✅ Environment variables loaded")
except ImportError:
    print("⚠️  python-dotenv not installed")

# Check API key
api_key = os.getenv('OPENAI_API_KEY')
print(f"🔑 OpenAI API key available: {api_key is not None}")

# Import framework components
from framework.agents.agent import Agent
from framework.tools.tool import Tool
from framework.decorators.agent import agent
from framework.services import ServiceRegistry

print("\n🔍 Testing auto-initialization fix:")

# Clear service registry to ensure clean state
ServiceRegistry.clear()
print("✅ ServiceRegistry cleared")

# Define the multiply function
def multiply(a: int, b: int) -> int:
    """Multiply two numbers together."""
    return a * b

# Test the exact pattern WITHOUT manually accessing llm_service
print("\n1️⃣  Testing agent.run() without manual llm_service access:")
try:
    # Step 1: Create decorated agent class
    @agent
    class ToolAgent(Agent):
        pass
    
    print("   ✅ ToolAgent class created with @agent decorator")
    
    # Step 2: Instantiate the agent
    tool_agent = ToolAgent()
    print(f"   ✅ ToolAgent instantiated: {tool_agent.name}")
    
    # Step 3: Create and register the tool
    multiply_tool = Tool(name="multiply", description="Multiply two numbers together", func=multiply)
    tool_agent.register_tool(multiply_tool)
    print(f"   ✅ multiply_tool registered with ToolAgent")
    print(f"   ✅ Available tools: {tool_agent.list_tools()}")
    
    # Step 4: Check if LLM service is in registry BEFORE run (should be False)
    has_service_before = ServiceRegistry.has('llm_service')
    print(f"   🔍 LLM service in registry before run: {has_service_before}")
    
    # Step 5: Test agent.run() directly (this should auto-initialize)
    print("   🔄 Testing tool_agent.run() directly (should auto-initialize):")
    
    async def test_agent_run():
        events = []
        async for event in tool_agent.run(
            input="Calculate 15 times 23 using the multiply tool",
            stream=True,
            verbose=True
        ):
            events.append(event)
            print(f"      Event: {event.type} - {event.content}")
        
        print(f"      📊 Total events: {len(events)}")
        return events
    
    # Run the test
    events = asyncio.run(test_agent_run())
    print("   ✅ tool_agent.run() completed successfully")
    
    # Step 6: Check if LLM service is in registry AFTER run (should be True)
    has_service_after = ServiceRegistry.has('llm_service')
    print(f"   🔍 LLM service in registry after run: {has_service_after}")
    
    if has_service_before == False and has_service_after == True:
        print("   ✅ Auto-initialization working correctly!")
    else:
        print("   ❌ Auto-initialization not working as expected")
    
except Exception as e:
    print(f"   ❌ Failed: {e}")
    import traceback
    traceback.print_exc()

print("\n�� Test complete!") 