"""
Real Service Integration Tests (pytest version)
==============================================

This test verifies that agents work correctly with REAL OpenAI services:
- Auto-initialization of LLM services from .env
- Real GPT model conversations
- Real tool calling via OpenAI function calling
- All streaming modes with actual GPT responses
- Complete end-to-end validation

This requires OpenAI API key in .env file and makes real API calls.
"""

import pytest
import os
from typing import List

# Load environment variables from .env file
try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

from framework.agents.agent import Agent
from framework.tools.tool import Tool
from framework.services import ServiceRegistry


class TestRealServiceIntegration:
    """Test agent integration with real OpenAI services."""
    
    def setup_method(self):
        """Set up for each test."""
        # Note: We don't clear the service registry here because
        # we want to test auto-initialization, and clearing it
        # prevents the agent from accessing the LLM service
        pass
    
    @pytest.mark.skipif(
        not os.getenv("OPENAI_API_KEY"), 
        reason="OPENAI_API_KEY not set - skipping real service tests"
    )
    @pytest.mark.e2e
    @pytest.mark.real_services
    @pytest.mark.asyncio
    async def test_real_gpt_conversation(self):
        """Test real conversation with GPT."""
        agent = Agent(name="RealAgent", description="Agent using real GPT services")
        
        events = []
        async for event in agent.run(
            input="Hello! Please respond with exactly 'Real service test successful' to confirm you're working.",
            stream=True,
            verbose=True
        ):
            events.append(event)
        
        # Check for specific response to confirm real service
        content = " ".join([str(e.content) for e in events if hasattr(e, 'content') and e.content])
        assert "Real service test successful" in content
        assert len(events) > 0
    
    @pytest.mark.skipif(
        not os.getenv("OPENAI_API_KEY"), 
        reason="OPENAI_API_KEY not set - skipping real service tests"
    )
    @pytest.mark.e2e
    @pytest.mark.real_services
    @pytest.mark.asyncio
    async def test_real_tool_calling(self):
        """Test real tool calling via OpenAI function calling."""
        # Create calculator tool
        def calculator_tool(operation: str, a: float, b: float) -> str:
            """Perform basic calculations."""
            if operation == "add":
                return f"{a} + {b} = {a + b}"
            elif operation == "multiply":
                return f"{a} × {b} = {a * b}"
            else:
                return f"Unknown operation: {operation}"
        
        calc_tool = Tool(
            name="calculator",
            description="Perform basic math operations",
            func=calculator_tool
        )
        
        # Create agent and register tool
        agent = Agent(name="RealToolAgent", description="Agent with real tool calling")
        agent.register_tool(calc_tool)
        
        events = []
        async for event in agent.run(
            input="Please use the calculator tool to calculate 15 + 27.",
            stream=True,
            verbose=True
        ):
            events.append(event)
        
        # Check that tool was called and result is correct
        content = " ".join([str(e.content) for e in events if hasattr(e, 'content') and e.content])
        assert "15 + 27 = 42" in content
        assert len(events) > 0
    
    @pytest.mark.skipif(
        not os.getenv("OPENAI_API_KEY"), 
        reason="OPENAI_API_KEY not set - skipping real service tests"
    )
    @pytest.mark.e2e
    @pytest.mark.real_services
    @pytest.mark.asyncio
    async def test_real_streaming_modes(self):
        """Test all streaming modes with real GPT."""
        agent = Agent(name="StreamingAgent", description="Agent for streaming tests")
        
        # Test different streaming combinations
        test_cases = [
            {"stream": True, "verbose": True, "name": "Full streaming"},
            {"stream": True, "verbose": False, "name": "Results only"},
            {"stream": False, "verbose": True, "name": "Lifecycle only"},
            {"stream": False, "verbose": False, "name": "END only"},
        ]
        
        for case in test_cases:
            events = []
            async for event in agent.run(
                input=f"Say 'Streaming test {case['name']} works'",
                stream=case['stream'],
                verbose=case['verbose']
            ):
                events.append(event)
            
            # Verify we got events and the expected response
            assert len(events) > 0
            content = " ".join([str(e.content) for e in events if hasattr(e, 'content') and e.content])
            assert "works" in content.lower()
    
    @pytest.mark.skipif(
        not os.getenv("OPENAI_API_KEY"), 
        reason="OPENAI_API_KEY not set - skipping real service tests"
    )
    @pytest.mark.e2e
    @pytest.mark.real_services
    @pytest.mark.asyncio
    async def test_real_auto_initialization(self):
        """Test that real services auto-initialize correctly."""
        # Clear services to test auto-initialization
        ServiceRegistry.clear()
        
        # Create agent - this should trigger auto-initialization
        agent = Agent(name="AutoInitAgent", description="Testing auto-initialization")
        
        # Access llm_service to trigger auto-initialization
        llm_service = agent.llm_service
        
        # Check if service was properly initialized
        assert ServiceRegistry.has('llm_service')
        assert 'OpenAI' in type(llm_service).__name__ 