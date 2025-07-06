"""
End-to-end tests for complete agent workflows.

These tests verify full agent workflows from start to finish,
including tool usage, conversation flow, and result generation.
"""

import pytest
from framework.testing import TestServiceFactory, TestAssertions, run_agent_with_timeout


class TestAgentWalkthrough:
    """End-to-end tests for agent workflows."""
    
    @pytest.mark.asyncio
    async def test_complete_calculation_workflow(self, mock_services):
        """Test complete workflow: question -> tool usage -> response."""
        # Create agent with calculator
        agent = TestServiceFactory.create_test_agent(name="E2ECalculatorAgent")
        
        from tools.basic.calculator import create_calculator_tool
        calculator = create_calculator_tool()
        agent.register_tool(calculator)
        
        # Run complete workflow with timeout
        events = await run_agent_with_timeout(
            agent, 
            "Please calculate 5 + 3 and explain the result",
            timeout=30.0
        )
        
        # Verify complete workflow
        assert len(events) > 0
        
        # Check for proper event sequence
        event_types = [event.get('type') for event in events]
        assert 'start' in event_types
        assert 'end' in event_types
        
        # Verify final result contains calculation
        end_events = [e for e in events if e.get('type') == 'end']
        if end_events:
            final_result = end_events[-1].get('result', '')
            assert '8' in str(final_result)
    
    @pytest.mark.asyncio
    async def test_multi_turn_conversation(self, mock_services):
        """Test multi-turn conversation workflow."""
        # Create agent
        agent = TestServiceFactory.create_test_agent(name="ConversationAgent")
        
        from tools.basic.calculator import create_calculator_tool
        calculator = create_calculator_tool()
        agent.register_tool(calculator)
        
        # First turn
        events1 = await run_agent_with_timeout(
            agent, 
            "Hello, can you calculate 10 + 15?",
            timeout=30.0
        )
        
        assert len(events1) > 0
        
        # Second turn (simulating conversation continuation)
        events2 = await run_agent_with_timeout(
            agent,
            "Now multiply that result by 2",
            timeout=30.0
        )
        
        assert len(events2) > 0
        
        # Both turns should have proper structure
        for events in [events1, events2]:
            event_types = [e.get('type') for e in events]
            assert 'start' in event_types
            assert 'end' in event_types
    
    @pytest.mark.asyncio
    async def test_agent_with_capabilities_workflow(self, mock_services):
        """Test agent with planning/reasoning capabilities."""
        # Create agent with capabilities
        agent = TestServiceFactory.create_test_agent(
            name="CapableAgent",
            enable_planning=True,
            enable_reasoning=True
        )
        
        # Run workflow that should trigger capabilities
        events = await run_agent_with_timeout(
            agent,
            "Help me plan a complex multi-step task",
            timeout=30.0
        )
        
        # Verify we got events
        assert len(events) > 0
        
        # Verify proper workflow structure
        TestAssertions.assert_streaming_behavior(events)
        TestAssertions.assert_agent_response(events, min_chunks=1)
    
    @pytest.mark.asyncio
    async def test_error_recovery_workflow(self, mock_services):
        """Test that agent can recover from errors gracefully."""
        # Create agent
        agent = TestServiceFactory.create_test_agent(name="ErrorRecoveryAgent")
        
        # Test with potentially problematic input
        events = await run_agent_with_timeout(
            agent,
            "This is a test message that should work fine",
            timeout=30.0
        )
        
        # Should get proper response even with edge cases
        assert len(events) > 0
        
        # Verify no error events in the response
        error_events = [e for e in events if e.get('type') == 'error']
        assert len(error_events) == 0
    
    @pytest.mark.asyncio
    async def test_streaming_behavior_e2e(self, mock_services):
        """Test end-to-end streaming behavior."""
        # Create agent
        agent = TestServiceFactory.create_test_agent(name="StreamingAgent")
        
        # Test streaming with longer response
        events = await run_agent_with_timeout(
            agent,
            "Please provide a detailed response about streaming mode",
            timeout=30.0
        )
        
        # Verify streaming behavior
        assert len(events) > 1  # Should have multiple events for streaming
        
        # Check event sequence
        TestAssertions.assert_streaming_behavior(events)
        
        # Verify we got substantial content
        content_events = [e for e in events if e.get('content')]
        assert len(content_events) > 0
    
    @pytest.mark.e2e
    @pytest.mark.slow
    @pytest.mark.asyncio
    async def test_comprehensive_agent_workflow(self, mock_services):
        """Comprehensive test of agent capabilities."""
        # Create fully-featured agent
        agent = TestServiceFactory.create_test_agent(
            name="ComprehensiveAgent",
            enable_planning=True,
            enable_reasoning=True,
            enable_reflection=True
        )
        
        # Add tools
        from tools.basic.calculator import create_calculator_tool
        calculator = create_calculator_tool()
        agent.register_tool(calculator)
        
        # Test comprehensive workflow
        events = await run_agent_with_timeout(
            agent,
            "Please calculate 15 + 27, then explain your reasoning process",
            timeout=45.0
        )
        
        # Verify comprehensive response
        assert len(events) > 0
        
        # Check for proper workflow
        TestAssertions.assert_streaming_behavior(events)
        TestAssertions.assert_agent_response(events, min_chunks=3)
        
        # Verify final result
        end_events = [e for e in events if e.get('type') == 'end']
        if end_events:
            final_result = end_events[-1].get('result', '')
            assert '42' in str(final_result)  # 15 + 27 = 42 