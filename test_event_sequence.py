#!/usr/bin/env python3
"""
Test to show the exact event sequence and identify the source of all events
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

print("\n🔍 Testing event sequence:")

# Define the multiply function
def multiply(a: int, b: int) -> int:
    """Multiply two numbers together."""
    return a * b

# Test the exact pattern
print("\n1️⃣  Testing event sequence:")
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
    
    # Step 4: Test agent.run() and analyze events
    print("   🔄 Testing tool_agent.run():")
    
    async def test_agent_run():
        events = []
        async for event in tool_agent.run(
            input="Calculate 15 times 23 using the multiply tool",
            stream=True,
            verbose=True
        ):
            events.append(event)
            print(f"      Event #{len(events)}: {event.type} | Call ID: {event.call_id} | Parent: {event.parent_call_id}")
            print(f"         Role: {event.metadata.type if event.metadata else 'None'}")
            print(f"         Content: {event.content}")
            print()
        
        return events
    
    # Run the test
    events = asyncio.run(test_agent_run())
    
    # Analyze the events
    print("   📊 Event Analysis:")
    print(f"      Total events: {len(events)}")
    
    # Group events by type
    event_types = {}
    for event in events:
        event_type = event.type
        if event_type not in event_types:
            event_types[event_type] = []
        event_types[event_type].append(event)
    
    for event_type, type_events in event_types.items():
        print(f"      {event_type}: {len(type_events)} events")
        for i, event in enumerate(type_events):
            role = event.metadata.type if event.metadata else "None"
            print(f"         {i+1}. Role: {role}, Call ID: {event.call_id}")
    
    # Check for duplicate END events
    end_events = [e for e in events if e.type == EventType.END]
    print(f"\n      END Events Analysis:")
    for i, event in enumerate(end_events):
        role = event.metadata.type if event.metadata else "None"
        print(f"         END #{i+1}: Role={role}, Call ID={event.call_id}, Parent={event.parent_call_id}")
    
    # Check for missing START events
    start_events = [e for e in events if e.type == EventType.START]
    print(f"\n      START Events Analysis:")
    for i, event in enumerate(start_events):
        role = event.metadata.type if event.metadata else "None"
        print(f"         START #{i+1}: Role={role}, Call ID={event.call_id}, Parent={event.parent_call_id}")
    
except Exception as e:
    print(f"   ❌ Failed: {e}")
    import traceback
    traceback.print_exc()

print("\n�� Test complete!") 