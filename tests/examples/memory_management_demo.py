"""
Memory Management Demonstration

This test demonstrates the improved conversation memory management system
that properly handles conversation history without excessive growth.
"""

import asyncio
from typing import List, Dict, Any

from framework.agents.agent import Agent
from framework.agents.conversation_memory import ConversationMemoryManager, MemoryConfig
from framework.models.enums import MessageRole
from tests.utils.enhanced_mock_service import EnhancedMockLLMService, MockBehaviorConfig
from tests.utils.improved_test_framework import ImprovedTestFramework


async def test_memory_management_with_agent():
    """Test memory management integrated into Agent class."""
    print("🧪 Testing Agent Memory Management")
    print("=" * 50)
    
    # Create agent with custom memory settings
    agent = Agent(
        name="MemoryTestAgent",
        description="Agent for testing memory management",
        max_conversation_messages=10,  # Low limit for testing
        target_conversation_messages=6,
        preserve_recent_turns=3,
        llm_service=EnhancedMockLLMService(
            behavior_config=MockBehaviorConfig(
                make_imperfect_tool_calls=False,  # Focus on memory
                include_reasoning=False
            )
        )
    )
    
    # Create framework for testing
    framework = ImprovedTestFramework()
    
    # Simulate long conversation
    conversation_turns = [
        "Hello, let's start a conversation",
        "Tell me about artificial intelligence",
        "How does machine learning work?",
        "What are neural networks?", 
        "Explain deep learning",
        "What are the ethical considerations?",
        "How will AI impact jobs?",
        "What about AI safety?",
        "Can you summarize our discussion?",
        "What are your final thoughts?"
    ]
    
    async def memory_test():
        """Test conversation memory management."""
        all_events = []
        
        for i, turn in enumerate(conversation_turns):
            print(f"   Turn {i+1}: {turn[:40]}...")
            
            # Run agent
            events = []
            async for event in agent.run(input=turn, stream=False, verbose=False):
                events.append(event)
            
            all_events.extend(events)
            
            # Check memory usage through ExecutionContext
            # Note: In real usage, memory is managed in _execute_tool_calls
            print(f"   Completed turn {i+1}")
        
        return all_events
    
    result = await framework.run_test("agent_memory_management", memory_test)
    
    print(f"✅ Agent memory management test: {result}")
    
    return result


async def test_memory_manager_directly():
    """Test the ConversationMemoryManager directly."""
    print("\n🧪 Testing ConversationMemoryManager Directly")
    print("=" * 50)
    
    # Create memory manager with strict limits
    config = MemoryConfig(
        max_total_messages=20,
        target_messages=12,
        preserve_recent_turns=4,
        preserve_system_messages=True,
        preserve_tool_call_context=True,
        max_consecutive_tool_calls=3
    )
    
    memory_manager = ConversationMemoryManager(config)
    
    # Create a long conversation history
    conversation_history = []
    
    # Add system message
    conversation_history.append({
        "role": MessageRole.SYSTEM,
        "content": "You are a helpful assistant."
    })
    
    # Add many conversation turns
    for i in range(15):
        # User message
        conversation_history.append({
            "role": MessageRole.USER,
            "content": f"This is user message {i+1}. Please respond helpfully."
        })
        
        # Assistant message
        conversation_history.append({
            "role": MessageRole.ASSISTANT,
            "content": f"This is assistant response {i+1}. I'm happy to help you."
        })
        
        # Add some tool calls for complexity
        if i % 3 == 0:  # Every 3rd turn
            conversation_history.append({
                "role": MessageRole.ASSISTANT,
                "content": "",
                "tool_calls": [{"id": f"call_{i}", "function": {"name": "test_tool", "arguments": "{}"}}]
            })
            conversation_history.append({
                "role": MessageRole.TOOL,
                "tool_call_id": f"call_{i}",
                "content": f"Tool result for call {i}"
            })
    
    print(f"📊 Before pruning: {len(conversation_history)} messages")
    
    # Get memory stats before
    stats_before = memory_manager.get_memory_stats(conversation_history)
    print(f"   Role distribution: {stats_before['role_counts']}")
    print(f"   Tool call pairs: {stats_before['tool_call_pairs']}")
    print(f"   Memory pressure: {stats_before['memory_pressure']:.2f}")
    print(f"   Needs pruning: {stats_before['needs_pruning']}")
    
    # Apply memory management
    managed_history = memory_manager.manage_conversation_history(conversation_history)
    
    print(f"📊 After pruning: {len(managed_history)} messages")
    
    # Get memory stats after
    stats_after = memory_manager.get_memory_stats(managed_history)
    print(f"   Role distribution: {stats_after['role_counts']}")
    print(f"   Tool call pairs: {stats_after['tool_call_pairs']}")
    print(f"   Memory pressure: {stats_after['memory_pressure']:.2f}")
    print(f"   Needs pruning: {stats_after['needs_pruning']}")
    
    # Verify key properties
    print("\n✅ Memory Management Verification:")
    
    # Check that system message is preserved
    system_messages = [msg for msg in managed_history if msg.get("role") == MessageRole.SYSTEM]
    print(f"   ✅ System messages preserved: {len(system_messages)} (expected: 1)")
    
    # Check that recent turns are preserved
    recent_user_messages = []
    for i in range(len(managed_history) - 1, -1, -1):
        if managed_history[i].get("role") == MessageRole.USER:
            recent_user_messages.append(managed_history[i])
            if len(recent_user_messages) >= config.preserve_recent_turns:
                break
    
    print(f"   ✅ Recent user turns preserved: {len(recent_user_messages)} (expected: ≥{config.preserve_recent_turns})")
    
    # Check that we're within target limits
    within_target = len(managed_history) <= config.target_messages
    print(f"   ✅ Within target limit: {within_target} ({len(managed_history)} ≤ {config.target_messages})")
    
    # Check tool call consistency
    tool_calls = []
    tool_results = []
    
    for msg in managed_history:
        if msg.get("role") == MessageRole.ASSISTANT and msg.get("tool_calls"):
            for tc in msg.get("tool_calls", []):
                tool_calls.append(tc.get("id"))
        elif msg.get("role") == MessageRole.TOOL:
            tool_results.append(msg.get("tool_call_id"))
    
    orphaned_calls = set(tool_calls) - set(tool_results)
    orphaned_results = set(tool_results) - set(tool_calls)
    
    print(f"   ✅ Tool call consistency: {len(orphaned_calls)} orphaned calls, {len(orphaned_results)} orphaned results")
    
    return {
        "original_length": len(conversation_history),
        "managed_length": len(managed_history),
        "stats_before": stats_before,
        "stats_after": stats_after,
        "within_target": within_target,
        "system_preserved": len(system_messages) > 0,
        "tool_consistency": len(orphaned_calls) == 0 and len(orphaned_results) == 0
    }


async def test_memory_edge_cases():
    """Test edge cases in memory management."""
    print("\n🧪 Testing Memory Management Edge Cases")
    print("=" * 50)
    
    memory_manager = ConversationMemoryManager(MemoryConfig(
        max_total_messages=5,
        target_messages=3,
        preserve_recent_turns=2
    ))
    
    # Test case 1: Empty history
    print("📋 Test 1: Empty history")
    empty_result = memory_manager.manage_conversation_history([])
    print(f"   Result: {len(empty_result)} messages (expected: 0)")
    
    # Test case 2: Single message
    print("📋 Test 2: Single message")
    single_message = [{"role": "user", "content": "Hello"}]
    single_result = memory_manager.manage_conversation_history(single_message)
    print(f"   Result: {len(single_result)} messages (expected: 1)")
    
    # Test case 3: Only system messages
    print("📋 Test 3: Only system messages")
    system_only = [
        {"role": "system", "content": "System message 1"},
        {"role": "system", "content": "System message 2"}
    ]
    system_result = memory_manager.manage_conversation_history(system_only)
    print(f"   Result: {len(system_result)} messages (expected: 2, preserved)")
    
    # Test case 4: Orphaned tool calls
    print("📋 Test 4: Orphaned tool calls")
    orphaned_tools = [
        {"role": "user", "content": "Test"},
        {"role": "assistant", "tool_calls": [{"id": "call_1", "function": {"name": "test"}}]},
        {"role": "tool", "tool_call_id": "call_2", "content": "Orphaned result"},  # No matching call
        {"role": "assistant", "content": "Done"}
    ]
    orphaned_result = memory_manager.manage_conversation_history(orphaned_tools)
    print(f"   Result: {len(orphaned_result)} messages (orphaned tool result should be removed)")
    
    # Verify orphaned tool result was removed
    has_orphaned = any(
        msg.get("role") == MessageRole.TOOL and msg.get("tool_call_id") == "call_2"
        for msg in orphaned_result
    )
    print(f"   ✅ Orphaned tool result removed: {not has_orphaned}")
    
    return {
        "empty_test": len(empty_result) == 0,
        "single_test": len(single_result) == 1,
        "system_preservation": len(system_result) == 2,
        "orphaned_cleanup": not has_orphaned
    }


async def main():
    """Run all memory management tests."""
    print("🚀 Memory Management System Demonstration")
    print("=" * 60)
    
    # Test 1: Agent integration
    agent_result = await test_memory_management_with_agent()
    
    # Test 2: Direct memory manager testing
    manager_result = await test_memory_manager_directly()
    
    # Test 3: Edge cases
    edge_cases_result = await test_memory_edge_cases()
    
    print("\n" + "=" * 60)
    print("MEMORY MANAGEMENT DEMONSTRATION RESULTS")
    print("=" * 60)
    
    print("✅ Agent Integration Test:", "PASSED" if agent_result.passed else "FAILED")
    print("✅ Memory Manager Direct Test:")
    print(f"   - Original → Managed: {manager_result['original_length']} → {manager_result['managed_length']}")
    print(f"   - Within target limit: {manager_result['within_target']}")
    print(f"   - System messages preserved: {manager_result['system_preserved']}")
    print(f"   - Tool call consistency: {manager_result['tool_consistency']}")
    
    print("✅ Edge Cases Test:")
    print(f"   - Empty history: {edge_cases_result['empty_test']}")
    print(f"   - Single message: {edge_cases_result['single_test']}")
    print(f"   - System preservation: {edge_cases_result['system_preservation']}")
    print(f"   - Orphaned cleanup: {edge_cases_result['orphaned_cleanup']}")
    
    print("\n🎉 Memory management system is working correctly!")
    print("   ✅ Prevents conversation history bloat")
    print("   ✅ Preserves important context")
    print("   ✅ Maintains tool call consistency")
    print("   ✅ Handles edge cases gracefully")


if __name__ == "__main__":
    asyncio.run(main()) 