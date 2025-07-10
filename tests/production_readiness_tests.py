"""
Production Readiness Test Suite for AgentFlow Framework

This test suite addresses the critical gaps identified in the framework review:
1. Real-world parameter validation scenarios
2. Concurrent agent stress testing
3. Memory management in long conversations
4. Production error recovery
5. Edge case coverage

These tests are designed to catch real issues that production usage would expose.
"""

import asyncio
import json
import time
import psutil
import gc
from typing import List, Dict, Any, Optional
from concurrent.futures import ThreadPoolExecutor
import pytest

from framework.agents.agent import Agent
from framework.agents.sub_agent import SubAgent
from framework.tools.tool import Tool
from framework.decorators.tool import tool
from framework.models.executable import Event, EventType


class ProductionReadinessTests:
    """
    Comprehensive production readiness testing suite.
    
    Tests real-world scenarios that would occur in production environments
    instead of idealistic mock scenarios.
    """
    
    async def test_parameter_validation_edge_cases(self):
        """Test parameter validation with realistic OpenAI response patterns."""
        
        @tool
        def data_processor(data: List[Dict[str, Any]], mode: str = "analysis") -> str:
            """Process structured data."""
            return f"Processed {len(data)} items in {mode} mode"
        
        agent = Agent("ValidationTestAgent")
        agent.register_tool(data_processor._tool)
        
        # Test Case 1: OpenAI sends primitive array instead of object array
        malformed_calls = [
            # What OpenAI actually sends vs what schema expects
            '{"data": [100, 200, 300], "mode": "analysis"}',  # Raw numbers
            '{"data": ["item1", "item2"], "mode": "analysis"}',  # Raw strings
            '{"data": [true, false, null], "mode": "analysis"}',  # Raw booleans
            '{"data": [{"incomplete": "obj"}, null], "mode": "analysis"}',  # Mixed types
        ]
        
        validation_failures = 0
        
        for call_args in malformed_calls:
            try:
                # This should fail with current implementation
                events = []
                async for event in agent.call_tool("data_processor", json.loads(call_args)):
                    events.append(event)
                
                # If we get here, validation is too permissive
                print(f"⚠️  Validation passed for malformed input: {call_args}")
                
            except ValueError as e:
                validation_failures += 1
                print(f"❌ Validation failed (expected): {e}")
            
            except Exception as e:
                print(f"💥 Unexpected error: {e}")
        
        # This reveals the core issue: high validation failure rate
        failure_rate = validation_failures / len(malformed_calls)
        print(f"📊 Parameter validation failure rate: {failure_rate:.1%}")
        
        # Production systems should have <5% validation failures
        assert failure_rate < 0.05, f"Validation failure rate too high: {failure_rate:.1%}"
    
    async def test_concurrent_agent_stress(self):
        """Test concurrent agent execution under realistic load."""
        
        @tool
        def cpu_intensive_task(iterations: int = 1000) -> str:
            """Simulate CPU-intensive work."""
            result = 0
            for i in range(iterations):
                result += i * i
            return f"Computed result: {result}"
        
        # Create multiple agents with shared resources
        agents = []
        for i in range(50):  # 50 concurrent agents
            agent = Agent(f"StressTestAgent_{i}")
            agent.register_tool(cpu_intensive_task._tool)
            agents.append(agent)
        
        # Record initial memory usage
        initial_memory = psutil.Process().memory_info().rss / 1024 / 1024  # MB
        
        # Execute all agents concurrently
        start_time = time.time()
        
        tasks = []
        for agent in agents:
            task = agent.run(f"Perform intensive computation with 500 iterations")
            tasks.append(task)
        
        # Collect results
        results = []
        for task in tasks:
            events = []
            async for event in task:
                events.append(event)
            results.append(events)
        
        end_time = time.time()
        final_memory = psutil.Process().memory_info().rss / 1024 / 1024  # MB
        
        # Analyze results
        execution_time = end_time - start_time
        memory_increase = final_memory - initial_memory
        
        print(f"📊 Concurrent Stress Test Results:")
        print(f"   Agents: {len(agents)}")
        print(f"   Execution time: {execution_time:.2f}s")
        print(f"   Memory increase: {memory_increase:.2f}MB")
        print(f"   Memory per agent: {memory_increase/len(agents):.2f}MB")
        
        # Production thresholds
        assert execution_time < 60, f"Execution too slow: {execution_time:.2f}s"
        assert memory_increase < 500, f"Memory usage too high: {memory_increase:.2f}MB"
        
        # Check for memory leaks
        gc.collect()
        post_gc_memory = psutil.Process().memory_info().rss / 1024 / 1024
        memory_leak = post_gc_memory - initial_memory
        assert memory_leak < 50, f"Memory leak detected: {memory_leak:.2f}MB"
    
    async def test_conversation_memory_management(self):
        """Test memory management in long conversations."""
        
        @tool
        def memory_intensive_tool(data_size: int = 1000) -> str:
            """Tool that processes large amounts of data."""
            large_data = ["x" * 1000 for _ in range(data_size)]
            return f"Processed {len(large_data)} items"
        
        agent = Agent("MemoryTestAgent")
        agent.register_tool(memory_intensive_tool._tool)
        
        initial_memory = psutil.Process().memory_info().rss / 1024 / 1024
        
        # Simulate long conversation (100 turns)
        for turn in range(100):
            async for event in agent.run(f"Process large dataset for turn {turn}"):
                pass  # Consume events
            
            # Check memory every 10 turns
            if turn % 10 == 0:
                current_memory = psutil.Process().memory_info().rss / 1024 / 1024
                memory_growth = current_memory - initial_memory
                print(f"Turn {turn}: Memory growth: {memory_growth:.2f}MB")
                
                # Memory should not grow unbounded
                assert memory_growth < 200, f"Memory growth too high at turn {turn}: {memory_growth:.2f}MB"
        
        # Test conversation history truncation
        # The framework should automatically truncate old conversation history
        final_memory = psutil.Process().memory_info().rss / 1024 / 1024
        total_growth = final_memory - initial_memory
        
        print(f"📊 Long Conversation Test Results:")
        print(f"   Turns: 100")
        print(f"   Total memory growth: {total_growth:.2f}MB")
        print(f"   Memory per turn: {total_growth/100:.2f}MB")
        
        # Production threshold: memory growth should be bounded
        assert total_growth < 100, f"Conversation memory not managed: {total_growth:.2f}MB"
    
    async def test_production_error_recovery(self):
        """Test error recovery in production-like failure scenarios."""
        
        @tool
        def unreliable_tool(failure_rate: float = 0.3) -> str:
            """Tool that fails randomly to simulate production issues."""
            import random
            if random.random() < failure_rate:
                raise RuntimeError("Simulated production failure")
            return "Success"
        
        agent = Agent("ErrorRecoveryAgent")
        agent.register_tool(unreliable_tool._tool)
        
        # Test scenarios
        test_cases = [
            ("High failure rate", 0.7),
            ("Medium failure rate", 0.3),
            ("Low failure rate", 0.1),
        ]
        
        for case_name, failure_rate in test_cases:
            print(f"\n🧪 Testing {case_name}")
            
            attempts = 20
            successes = 0
            errors = 0
            
            for attempt in range(attempts):
                try:
                    events = []
                    async for event in agent.run(f"Run unreliable tool with {failure_rate} failure rate"):
                        events.append(event)
                    
                    # Check if we got a valid response
                    success_events = [e for e in events if e.type == EventType.DELTA and "Success" in str(e.content)]
                    if success_events:
                        successes += 1
                    else:
                        errors += 1
                
                except Exception as e:
                    errors += 1
                    print(f"   Error in attempt {attempt}: {e}")
            
            success_rate = successes / attempts
            print(f"   Success rate: {success_rate:.1%}")
            print(f"   Successes: {successes}, Errors: {errors}")
            
            # Production systems should handle failures gracefully
            # Even with high failure rates, the framework should not crash
            assert success_rate > 0.1, f"Framework cannot handle {case_name}"
    
    async def test_malformed_openai_responses(self):
        """Test handling of malformed OpenAI API responses."""
        
        @tool
        def json_processor(data: Dict[str, Any]) -> str:
            """Process JSON data."""
            return f"Processed keys: {list(data.keys())}"
        
        agent = Agent("MalformedResponseAgent")
        agent.register_tool(json_processor._tool)
        
        # Simulate malformed responses that OpenAI sometimes sends
        malformed_inputs = [
            '{"data": {incomplete": "json"}',  # Invalid JSON
            '{"data": null}',  # Null data
            '{"data": "string_instead_of_object"}',  # Wrong type
            '{"wrong_param": {"key": "value"}}',  # Wrong parameter name
            '{}',  # Empty object
        ]
        
        handled_gracefully = 0
        
        for malformed_input in malformed_inputs:
            try:
                # Try to call the tool with malformed input
                events = []
                async for event in agent.call_tool("json_processor", json.loads(malformed_input)):
                    events.append(event)
                
                # If we get here, the framework handled it gracefully
                handled_gracefully += 1
                print(f"✅ Handled gracefully: {malformed_input}")
                
            except json.JSONDecodeError:
                print(f"❌ JSON parsing failed: {malformed_input}")
            except Exception as e:
                print(f"💥 Framework error: {e}")
        
        graceful_handling_rate = handled_gracefully / len(malformed_inputs)
        print(f"📊 Graceful handling rate: {graceful_handling_rate:.1%}")
        
        # Production systems should handle most malformed inputs gracefully
        assert graceful_handling_rate > 0.6, f"Poor error handling: {graceful_handling_rate:.1%}"
    
    async def test_schema_openai_mismatch(self):
        """Test the core schema mismatch issue between AgentFlow and OpenAI."""
        
        @tool
        def complex_data_tool(
            items: List[Dict[str, Any]], 
            metadata: Optional[Dict[str, str]] = None
        ) -> str:
            """Process complex structured data."""
            return f"Processed {len(items)} items with metadata"
        
        agent = Agent("SchemaMismatchAgent")
        agent.register_tool(complex_data_tool._tool)
        
        # Test the exact scenario from the review prompt
        test_cases = [
            {
                "name": "OpenAI sends primitive array",
                "input": {"items": [100, 150, 200], "metadata": {"source": "test"}},
                "expected_error": "Input should be a valid dictionary"
            },
            {
                "name": "OpenAI sends mixed types",
                "input": {"items": [{"valid": "object"}, "invalid_string", 123], "metadata": None},
                "expected_error": "Input should be a valid dictionary"
            },
            {
                "name": "OpenAI sends null instead of object",
                "input": {"items": [null, null], "metadata": {"source": "test"}},
                "expected_error": "Input should be a valid dictionary"
            }
        ]
        
        schema_mismatches = 0
        
        for test_case in test_cases:
            try:
                events = []
                async for event in agent.call_tool("complex_data_tool", test_case["input"]):
                    events.append(event)
                
                print(f"⚠️  Schema mismatch not caught: {test_case['name']}")
                
            except Exception as e:
                if test_case["expected_error"] in str(e):
                    schema_mismatches += 1
                    print(f"❌ Expected schema mismatch: {test_case['name']}")
                else:
                    print(f"💥 Unexpected error: {e}")
        
        mismatch_rate = schema_mismatches / len(test_cases)
        print(f"📊 Schema mismatch rate: {mismatch_rate:.1%}")
        
        # This test reveals the core issue - high schema mismatch rate
        # Production systems should have robust schema handling
        assert mismatch_rate < 0.2, f"Schema mismatch rate too high: {mismatch_rate:.1%}"
    
    async def run_all_production_tests(self):
        """Run all production readiness tests."""
        print("🚀 Starting Production Readiness Test Suite")
        print("=" * 60)
        
        tests = [
            ("Parameter Validation Edge Cases", self.test_parameter_validation_edge_cases),
            ("Concurrent Agent Stress", self.test_concurrent_agent_stress),
            ("Conversation Memory Management", self.test_conversation_memory_management),
            ("Production Error Recovery", self.test_production_error_recovery),
            ("Malformed OpenAI Responses", self.test_malformed_openai_responses),
            ("Schema-OpenAI Mismatch", self.test_schema_openai_mismatch),
        ]
        
        passed = 0
        failed = 0
        
        for test_name, test_func in tests:
            print(f"\n🧪 Running: {test_name}")
            try:
                await test_func()
                print(f"✅ PASSED: {test_name}")
                passed += 1
            except Exception as e:
                print(f"❌ FAILED: {test_name} - {e}")
                failed += 1
        
        print(f"\n📊 Production Readiness Summary:")
        print(f"   Passed: {passed}")
        print(f"   Failed: {failed}")
        print(f"   Success Rate: {passed/(passed+failed):.1%}")
        
        if failed > 0:
            print(f"\n💥 PRODUCTION READINESS: NOT READY")
            print(f"   {failed} critical issues must be resolved before deployment")
        else:
            print(f"\n🎉 PRODUCTION READINESS: READY")


# Usage
async def main():
    """Run the production readiness test suite."""
    test_suite = ProductionReadinessTests()
    await test_suite.run_all_production_tests()


if __name__ == "__main__":
    asyncio.run(main()) 