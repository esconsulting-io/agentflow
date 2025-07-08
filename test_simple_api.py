#!/usr/bin/env python3
"""
Test the new stream and verbose control logic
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

# Import framework components
from framework.agents.agent import Agent
from framework.tools.tool import Tool
from framework.decorators.agent import agent
from framework.models.executable import EventType

print("\n🔍 Testing stream and verbose control:")

# Define the multiply function
def multiply(a: int, b: int) -> int:
    """Multiply two numbers together."""
    return a * b

# Test the new API
print("\n1️⃣  Testing different stream/verbose combinations:")
try:
    # Step 1: Create decorated agent class
    @agent
    class ToolAgent(Agent):
        pass
    
    # Step 2: Instantiate the agent
    tool_agent = ToolAgent()
    
    # Step 3: Create and register the tool
    multiply_tool = Tool(name="multiply", description="Multiply two numbers together", func=multiply)
    tool_agent.register_tool(multiply_tool)
    
    async def test_combinations():
        print("   🔄 Testing stream=False, verbose=False (should only get END event):")
        events = []
        async for event in tool_agent.run("Calculate 15 times 23", stream=False, verbose=False):
            events.append(event)
            print(f"      Event: {event.type} | Content: {event.content}")
        
        print(f"      Total events: {len(events)}")
        if len(events) == 1 and events[0].type == EventType.END:
            print("      ✅ Correct: Only END event")
            result = events[0].content.get('result') if isinstance(events[0].content, dict) else events[0].content
            print(f"      Result: {result}")
        else:
            print("      ❌ Wrong: Expected only END event")
        
        print("\n   🔄 Testing stream=True, verbose=False (should get DELTA + END events):")
        events = []
        async for event in tool_agent.run("Calculate 10 times 5", stream=True, verbose=False):
            events.append(event)
            print(f"      Event: {event.type} | Content: {event.content}")
        
        print(f"      Total events: {len(events)}")
        event_types = [e.type for e in events]
        print(f"      Event types: {event_types}")
        
        print("\n   🔄 Testing stream=True, verbose=True (should get START + DELTA + END events):")
        events = []
        async for event in tool_agent.run("Calculate 7 times 8", stream=True, verbose=True):
            events.append(event)
            print(f"      Event: {event.type} | Content: {event.content}")
        
        print(f"      Total events: {len(events)}")
        event_types = [e.type for e in events]
        print(f"      Event types: {event_types}")
        
        return events
    
    # Run the test
    events = asyncio.run(test_combinations())
    
    print(f"\n   ✅ All tests completed!")
    
except Exception as e:
    print(f"   ❌ Failed: {e}")
    import traceback
    traceback.print_exc()

print("\n�� Test complete!") 