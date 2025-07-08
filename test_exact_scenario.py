#!/usr/bin/env python3
"""
Test the exact scenario from the notebook:
@agent
class ToolAgent(Agent):
    pass
tool_agent = ToolAgent()
tool_agent.register_tool(multiply_tool)
tool_agent.run()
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

print("\n🔍 Testing exact notebook scenario:")

# Define the multiply function (like in the notebook)
def multiply(a: int, b: int) -> int:
    """Multiply two numbers together.
    
    Args:
        a: First number
        b: Second number
    Returns:
        int: The product of a and b
    """
    return a * b

# Test the exact pattern from the notebook
print("\n1️⃣  Testing exact notebook pattern:")
try:
    # Step 1: Create decorated agent class
    @agent
    class ToolAgent(Agent):
        pass
    
    print("   ✅ ToolAgent class created with @agent decorator")
    
    # Step 2: Instantiate the agent
    tool_agent = ToolAgent()
    print(f"   ✅ ToolAgent instantiated: {tool_agent.name}")
    print(f"   ✅ ToolAgent description: {tool_agent.description}")
    
    # Step 3: Create and register the tool
    multiply_tool = Tool(name="multiply", description="Multiply two numbers together", func=multiply)
    tool_agent.register_tool(multiply_tool)
    print(f"   ✅ multiply_tool registered with ToolAgent")
    print(f"   ✅ Available tools: {tool_agent.list_tools()}")
    
    # Step 4: Test LLM service access (this should auto-initialize)
    print("   🔄 Testing LLM service access:")
    llm_service = tool_agent.llm_service
    print(f"   ✅ LLM service: {type(llm_service).__name__}")
    
    # Step 5: Test agent.run() (this is where the error might occur)
    print("   🔄 Testing tool_agent.run():")
    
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
    
except Exception as e:
    print(f"   ❌ Failed: {e}")
    import traceback
    traceback.print_exc()

print("\n�� Test complete!") 