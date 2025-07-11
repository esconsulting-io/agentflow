#!/usr/bin/env python3
"""
Debug Tool Calling

Simple script to debug tool calling issues in the framework.
"""

import asyncio
import os
import sys
from typing import List

# Add parent directory to path for imports
current_dir = os.path.dirname(os.path.abspath(__file__))
if current_dir not in sys.path:
    sys.path.insert(0, current_dir)

# Framework imports
from framework.agents.agent import Agent
from framework.tools.tool import Tool
from framework.decorators.tool import tool
from framework.models.executable import Event, EventType

@tool
def simple_math_tool(operation: str, a: float, b: float) -> str:
    """Simple math tool for debugging."""
    if operation == "add":
        result = a + b
    elif operation == "multiply":
        result = a * b
    else:
        raise ValueError(f"Unknown operation: {operation}")
    
    return f"The result of {a} {operation} {b} is {result}"

async def debug_tool_calling():
    """Debug tool calling functionality."""
    print("🔧 Debugging Tool Calling")
    print("=" * 50)
    
    # Check OpenAI API key
    if not os.getenv("OPENAI_API_KEY"):
        print("❌ OPENAI_API_KEY not found")
        return False
    
    print("✅ OpenAI API key found")
    
    # Create agent
    agent = Agent(
        name="DebugAgent",
        description="Agent for debugging tool calling",
        llm_config={
            "model": "gpt-4o-mini",
            "temperature": 0.1,
            "max_tokens": 200
        }
    )
    
    print(f"✅ Agent created: {agent.name}")
    
    # Register tool
    agent.register_tool(simple_math_tool._tool)
    print(f"✅ Tool registered: {simple_math_tool._tool.name}")
    
    # Check tool definitions
    tool_definitions = agent.get_tool_definitions()
    print(f"📋 Tool definitions count: {len(tool_definitions)}")
    
    if tool_definitions:
        print("📋 Tool definition:")
        import json
        print(json.dumps(tool_definitions[0], indent=2))
    else:
        print("❌ No tool definitions found!")
        return False
    
    # Test tool calling
    print("\n🧪 Testing tool calling...")
    
    test_input = "Use the simple_math_tool to add 5 and 3"
    print(f"Input: {test_input}")
    
    events = []
    try:
        async for event in agent.run(
            input=test_input,
            stream=True,
            verbose=True
        ):
            events.append(event)
            print(f"Event: {event.type} - {str(event.content)[:100]}...")
    except Exception as e:
        print(f"❌ Error during execution: {e}")
        import traceback
        traceback.print_exc()
        return False
    
    print(f"\n📊 Total events: {len(events)}")
    
    # Analyze events
    delta_events = [e for e in events if e.type == EventType.DELTA]
    error_events = [e for e in events if e.type == EventType.ERROR]
    
    print(f"📊 Delta events: {len(delta_events)}")
    print(f"📊 Error events: {len(error_events)}")
    
    if error_events:
        print("❌ Error events found:")
        for event in error_events:
            print(f"   - {event.content}")
        return False
    
    # Check for tool usage
    tool_used = False
    correct_result = False
    
    for event in delta_events:
        if event.content:
            content_str = str(event.content)
            print(f"Content: {content_str}")
            
            if "simple_math_tool" in content_str:
                tool_used = True
                print("✅ Tool was mentioned in response")
            
            if "8" in content_str or "eight" in content_str.lower():
                correct_result = True
                print("✅ Correct result found")
    
    if not tool_used:
        print("❌ Tool was not used")
        return False
    
    if not correct_result:
        print("⚠️  Correct result not found, but tool was used")
    
    print("\n🎉 Tool calling debug complete!")
    return True

if __name__ == "__main__":
    success = asyncio.run(debug_tool_calling())
    sys.exit(0 if success else 1) 