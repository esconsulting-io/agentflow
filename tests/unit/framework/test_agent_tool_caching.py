"""
Test cases for Agent tool definition caching and dynamic tool selection.

This tests the smart caching mechanism that handles frontend tool selection
changes while maintaining optimal performance.
"""

import pytest
from unittest.mock import Mock

from framework.agents.agent import Agent
from framework.tools.tool import Tool


class TestAgentToolCaching:
    """Test agent tool definition caching behavior."""

    def setup_method(self):
        """Set up test fixtures with mock tools."""
        self.agent = Agent(name="TestAgent", description="Test agent for caching")
        
        # Create mock tools
        async def mock_email_func(): return "email result"
        async def mock_meeting_func(): return "meeting result"
        async def mock_task_func(): return "task result"
        async def mock_salesforce_func(): return "salesforce result"
        
        self.email_tool = Tool(name="email_tool", description="Email operations", func=mock_email_func)
        self.meeting_tool = Tool(name="meeting_tool", description="Meeting operations", func=mock_meeting_func)
        self.task_tool = Tool(name="task_tool", description="Task operations", func=mock_task_func)
        self.salesforce_tool = Tool(name="salesforce_tool", description="Salesforce operations", func=mock_salesforce_func)
        
        # Register tools with agent
        self.agent.tool_manager.register_tool(self.email_tool)
        self.agent.tool_manager.register_tool(self.meeting_tool)
        self.agent.tool_manager.register_tool(self.task_tool)
        self.agent.tool_manager.register_tool(self.salesforce_tool)

    def test_default_tool_caching(self):
        """Test that default tool definitions are cached properly."""
        # Access default tools multiple times
        tools1 = self.agent.get_tool_definitions
        tools2 = self.agent.get_tool_definitions
        
        # Should return same cached object
        assert tools1 is tools2, "Default tool definitions should be cached"
        assert len(tools1) == 4, "Should return all 4 registered tools"

    def test_filtered_tool_caching(self):
        """Test that filtered tool selections are cached separately."""
        # Test with None (should use default cache)
        tools_none = self.agent.get_filtered_tool_definitions(None)
        tools_default = self.agent.get_tool_definitions
        assert tools_none is tools_default, "None selection should use default cache"
        
        # Test with specific selection
        selection1 = ['email_tool', 'meeting_tool']
        tools_filtered1a = self.agent.get_filtered_tool_definitions(selection1)
        tools_filtered1b = self.agent.get_filtered_tool_definitions(selection1)
        
        # Same selection should return cached object
        assert tools_filtered1a is tools_filtered1b, "Same tool selection should be cached"
        assert len(tools_filtered1a) == 2, "Should return 2 filtered tools"
        
        # Different selection should create new cache entry
        selection2 = ['task_tool', 'salesforce_tool'] 
        tools_filtered2 = self.agent.get_filtered_tool_definitions(selection2)
        
        assert tools_filtered1a is not tools_filtered2, "Different selections should create separate cache entries"
        assert len(tools_filtered2) == 2, "Should return 2 different filtered tools"

    def test_cache_key_generation(self):
        """Test that cache keys are generated correctly."""
        # Clear any existing cache
        self.agent.invalidate_tool_cache()
        
        # Generate different selections
        self.agent.get_filtered_tool_definitions(['email_tool', 'meeting_tool'])
        self.agent.get_filtered_tool_definitions(['task_tool'])
        self.agent.get_filtered_tool_definitions(['salesforce_tool', 'email_tool'])
        
        # Check cache structure
        assert hasattr(self.agent, '_tool_definitions_cache'), "Cache should be initialized"
        
        cache_keys = set(self.agent._tool_definitions_cache.keys())
        expected_keys = {'email_tool|meeting_tool', 'task_tool', 'email_tool|salesforce_tool'}
        
        assert cache_keys == expected_keys, f"Cache keys should match expected: {cache_keys} vs {expected_keys}"

    def test_cache_invalidation(self):
        """Test that cache invalidation works properly."""
        # Create cached entries
        selection = ['email_tool', 'meeting_tool']
        tools_before = self.agent.get_filtered_tool_definitions(selection)
        default_before = self.agent.get_tool_definitions
        
        # Invalidate cache
        self.agent.invalidate_tool_cache()
        
        # Get tools again after invalidation
        tools_after = self.agent.get_filtered_tool_definitions(selection)
        default_after = self.agent.get_tool_definitions
        
        # Should be different objects (newly generated)
        assert tools_before is not tools_after, "Filtered cache should be invalidated"
        assert default_before is not default_after, "Default cache should be invalidated"
        
        # But content should be identical
        assert len(tools_before) == len(tools_after), "Tool count should remain same"
        assert len(default_before) == len(default_after), "Default tool count should remain same"

    def test_frontend_tool_selection_simulation(self):
        """Test simulation of frontend tool selection changes."""
        print('Simulating frontend tool selection workflow...')
        
        # Simulate user's first request with email + meeting tools
        request1_tools = ['email_tool', 'meeting_tool']
        tools1 = self.agent.get_filtered_tool_definitions(request1_tools)
        print(f'Request 1: {len(tools1)} tools for {request1_tools}')
        
        # Simulate user changes selection to task + salesforce
        request2_tools = ['task_tool', 'salesforce_tool'] 
        tools2 = self.agent.get_filtered_tool_definitions(request2_tools)
        print(f'Request 2: {len(tools2)} tools for {request2_tools}')
        
        # Simulate user goes back to first selection
        tools3 = self.agent.get_filtered_tool_definitions(request1_tools) 
        print(f'Request 3: {len(tools3)} tools for {request1_tools}')
        
        # Verify caching behavior
        assert tools1 is tools3, 'First selection should be cached and reused'
        assert tools1 is not tools2, 'Different selections should not interfere'
        
        # Check cache has both selections
        cache_keys = set(self.agent._tool_definitions_cache.keys())
        expected = {'email_tool|meeting_tool', 'salesforce_tool|task_tool'}
        assert cache_keys == expected, f'Cache should have both selections: {cache_keys}'
        
        print('✅ Frontend simulation test passed!')

    def test_performance_characteristics(self):
        """Test that caching provides performance benefits."""
        import time
        
        selection = ['email_tool', 'meeting_tool']
        
        # Time first call (cache miss)
        start1 = time.perf_counter()
        tools1 = self.agent.get_filtered_tool_definitions(selection)
        time1 = time.perf_counter() - start1
        
        # Time second call (cache hit)
        start2 = time.perf_counter()  
        tools2 = self.agent.get_filtered_tool_definitions(selection)
        time2 = time.perf_counter() - start2
        
        print(f'First call (cache miss): {time1*1000:.2f}ms')
        print(f'Second call (cache hit): {time2*1000:.2f}ms')
        print(f'Performance improvement: {(time1/time2):.1f}x faster')
        
        # Cache hit should be significantly faster
        assert time2 < time1, 'Cached call should be faster than initial call'
        assert tools1 is tools2, 'Should return same cached object'


if __name__ == '__main__':
    test = TestAgentToolCaching()
    test.setup_method()
    
    print('Running all smart caching tests...\n')
    
    test.test_default_tool_caching()
    print('✅ Default caching test passed\n')
    
    test.test_filtered_tool_caching() 
    print('✅ Filtered caching test passed\n')
    
    test.test_cache_key_generation()
    print('✅ Cache key generation test passed\n')
    
    test.test_cache_invalidation()
    print('✅ Cache invalidation test passed\n')
    
    test.test_frontend_tool_selection_simulation()
    print('✅ Frontend simulation test passed\n')
    
    test.test_performance_characteristics()
    print('✅ Performance test passed\n')
    
    print('🎉 ALL SMART CACHING TESTS PASSED!')
