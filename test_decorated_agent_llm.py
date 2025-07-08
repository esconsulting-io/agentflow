#!/usr/bin/env python3
"""
Test decorated agent LLM service auto-initialization
"""

import os
import sys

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
from framework.decorators.agent import agent
from framework.services import ServiceRegistry

print("\n🔍 Testing decorated agent LLM service:")

# Test 1: Regular Agent (should work)
print("\n1️⃣  Testing regular Agent:")
try:
    regular_agent = Agent(name="RegularAgent", description="Regular agent")
    llm_service = regular_agent.llm_service
    print(f"   ✅ Regular agent LLM service: {type(llm_service).__name__}")
except Exception as e:
    print(f"   ❌ Regular agent failed: {e}")

# Test 2: Decorated Agent (this is where the issue might be)
print("\n2️⃣  Testing decorated Agent:")
try:
    @agent(name="DecoratedAgent", description="Decorated agent")
    class DecoratedAgent(Agent):
        """A decorated agent for testing."""
        pass
    
    decorated_agent = DecoratedAgent()
    print(f"   ✅ Decorated agent created: {decorated_agent.name}")
    print(f"   ✅ Decorated agent description: {decorated_agent.description}")
    
    # Try to access LLM service
    llm_service = decorated_agent.llm_service
    print(f"   ✅ Decorated agent LLM service: {type(llm_service).__name__}")
    
except Exception as e:
    print(f"   ❌ Decorated agent failed: {e}")
    import traceback
    traceback.print_exc()

# Test 3: Decorated Agent with Tool (your ToolAgent scenario)
print("\n3️⃣  Testing decorated Agent with tool:")
try:
    @agent(name="ToolAgent", description="Agent with tool capabilities")
    class ToolAgent(Agent):
        """Agent with tool capabilities."""
        pass
    
    tool_agent = ToolAgent()
    print(f"   ✅ ToolAgent created: {tool_agent.name}")
    
    # Try to access LLM service
    llm_service = tool_agent.llm_service
    print(f"   ✅ ToolAgent LLM service: {type(llm_service).__name__}")
    
    # Test running the agent
    print("   🔄 Testing ToolAgent.run():")
    import asyncio
    
    async def test_agent_run():
        events = []
        async for event in tool_agent.run(
            input="Hello! Please respond with a simple greeting.",
            stream=True,
            verbose=True
        ):
            events.append(event)
            print(f"      Event: {event.type} - {event.content}")
        
        print(f"      📊 Total events: {len(events)}")
        return events
    
    # Run the test
    events = asyncio.run(test_agent_run())
    print(f"   ✅ ToolAgent.run() completed successfully")
    
except Exception as e:
    print(f"   ❌ ToolAgent failed: {e}")
    import traceback
    traceback.print_exc()

print("\n�� Test complete!") 