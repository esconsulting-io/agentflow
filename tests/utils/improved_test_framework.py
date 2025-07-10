"""
Improved Test Framework

This module provides a comprehensive test framework that properly detects and
fails on real errors instead of masking them with false positives.
"""

import asyncio
import traceback
import time
import io
import sys
from contextlib import redirect_stderr, redirect_stdout
from typing import List, Dict, Any, Optional, Callable, AsyncIterator
from dataclasses import dataclass

from .test_error_detection import TestValidator, DetectedError, ErrorSeverity
from framework.models.executable import Event


@dataclass
class TestResult:
    """Comprehensive test result with error detection."""
    test_name: str
    passed: bool
    execution_time: float
    events: List[Event]
    errors: List[DetectedError]
    logs: str
    error_summary: str
    critical_error_count: int
    regular_error_count: int
    warning_count: int
    
    def __str__(self) -> str:
        status = "✅ PASSED" if self.passed else "❌ FAILED"
        return f"{status} {self.test_name} ({self.execution_time:.2f}s)"


class ImprovedTestFramework:
    """
    Enhanced test framework with comprehensive error detection.
    """
    
    def __init__(self):
        self.validator = TestValidator()
        self.results: List[TestResult] = []
        
    async def run_test(
        self,
        test_name: str,
        test_func: Callable,
        *args,
        **kwargs
    ) -> TestResult:
        """
        Run a single test with comprehensive error detection.
        """
        print(f"🧪 Running: {test_name}")
        
        # Capture output
        stdout_capture = io.StringIO()
        stderr_capture = io.StringIO()
        
        start_time = time.time()
        events = []
        exceptions = []
        
        try:
            # Redirect output to capture logs
            with redirect_stdout(stdout_capture), redirect_stderr(stderr_capture):
                result = await test_func(*args, **kwargs)
                
                # If test function returns events, capture them
                if isinstance(result, list):
                    events = result
                elif hasattr(result, '__iter__'):
                    events = list(result)
                
        except Exception as e:
            exceptions.append(e)
            print(f"   ❌ {test_name}: EXCEPTION - {type(e).__name__}: {str(e)}")
            
        execution_time = time.time() - start_time
        
        # Capture all output
        logs = stdout_capture.getvalue() + stderr_capture.getvalue()
        
        # Validate test execution
        validation_result = self.validator.validate_test_execution(
            test_name=test_name,
            events=events,
            logs=logs,
            exceptions=exceptions
        )
        
        # Create comprehensive test result
        test_result = TestResult(
            test_name=test_name,
            passed=validation_result["passed"],
            execution_time=execution_time,
            events=events,
            errors=validation_result["errors"],
            logs=logs,
            error_summary=validation_result["failure_summary"],
            critical_error_count=validation_result["critical_error_count"],
            regular_error_count=validation_result["regular_error_count"],
            warning_count=validation_result["warning_count"]
        )
        
        # Report result
        if test_result.passed:
            print(f"   ✅ {test_name}: PASSED ({execution_time:.2f}s)")
        else:
            print(f"   ❌ {test_name}: FAILED ({execution_time:.2f}s)")
            print(f"      Errors: {test_result.critical_error_count} critical, {test_result.regular_error_count} regular")
            if test_result.error_summary:
                print(f"      Summary: {test_result.error_summary}")
        
        self.results.append(test_result)
        return test_result
    
    async def run_test_suite(
        self,
        test_suite: List[Dict[str, Any]]
    ) -> Dict[str, Any]:
        """
        Run a complete test suite with comprehensive reporting.
        
        Args:
            test_suite: List of test configurations, each containing:
                - name: Test name
                - func: Test function
                - args: Arguments for test function
                - kwargs: Keyword arguments for test function
        """
        print("🧪 Starting Improved Test Suite")
        print("=" * 60)
        
        total_start_time = time.time()
        
        for test_config in test_suite:
            test_name = test_config["name"]
            test_func = test_config["func"]
            test_args = test_config.get("args", [])
            test_kwargs = test_config.get("kwargs", {})
            
            await self.run_test(test_name, test_func, *test_args, **test_kwargs)
        
        total_execution_time = time.time() - total_start_time
        
        # Generate comprehensive report
        return self.generate_report(total_execution_time)
    
    def generate_report(self, total_execution_time: float) -> Dict[str, Any]:
        """Generate comprehensive test report."""
        passed_tests = [r for r in self.results if r.passed]
        failed_tests = [r for r in self.results if not r.passed]
        
        total_critical_errors = sum(r.critical_error_count for r in self.results)
        total_regular_errors = sum(r.regular_error_count for r in self.results)
        total_warnings = sum(r.warning_count for r in self.results)
        
        report = {
            "total_tests": len(self.results),
            "passed_tests": len(passed_tests),
            "failed_tests": len(failed_tests),
            "pass_rate": len(passed_tests) / len(self.results) * 100 if self.results else 0,
            "total_execution_time": total_execution_time,
            "total_critical_errors": total_critical_errors,
            "total_regular_errors": total_regular_errors,
            "total_warnings": total_warnings,
            "failed_test_details": [
                {
                    "name": r.test_name,
                    "error_summary": r.error_summary,
                    "critical_errors": r.critical_error_count,
                    "regular_errors": r.regular_error_count
                }
                for r in failed_tests
            ]
        }
        
        # Print summary
        print("\n" + "=" * 60)
        print("TEST SUITE SUMMARY")
        print("=" * 60)
        
        if failed_tests:
            print(f"❌ {len(failed_tests)}/{len(self.results)} tests FAILED")
            print(f"   Critical errors: {total_critical_errors}")
            print(f"   Regular errors: {total_regular_errors}")
            print(f"   Warnings: {total_warnings}")
        else:
            print(f"✅ All {len(self.results)} tests PASSED")
        
        print(f"⏱️  Total execution time: {total_execution_time:.2f}s")
        print(f"📊 Pass rate: {report['pass_rate']:.1f}%")
        
        if failed_tests:
            print("\nFAILED TESTS:")
            for test_result in failed_tests:
                print(f"  ❌ {test_result.test_name}")
                if test_result.error_summary:
                    # Print first few lines of error summary
                    lines = test_result.error_summary.split('\n')[:3]
                    for line in lines:
                        print(f"     {line}")
        
        return report


class TestEventCollector:
    """
    Enhanced event collector with error detection.
    """
    
    def __init__(self):
        self.validator = TestValidator()
        
    async def collect_events_with_validation(
        self,
        async_iterator: AsyncIterator[Event],
        test_name: str = "unknown"
    ) -> List[Event]:
        """
        Collect events from async iterator with error detection.
        """
        events = []
        
        try:
            async for event in async_iterator:
                events.append(event)
                
                # Check for immediate errors in each event
                if hasattr(event, 'type') and event.type == 'ERROR':
                    print(f"   ⚠️  Error event detected in {test_name}: {event.content}")
                    
        except Exception as e:
            print(f"   ❌ Exception during event collection for {test_name}: {type(e).__name__}: {str(e)}")
            raise
        
        # Validate collected events
        errors = self.validator.validate_tool_calls(events)
        if errors:
            print(f"   ⚠️  {len(errors)} validation errors detected in {test_name}")
            for error in errors:
                print(f"      - {error}")
        
        return events


def create_test_function_wrapper(original_func: Callable) -> Callable:
    """
    Create a wrapper for existing test functions to add error detection.
    """
    async def wrapper(*args, **kwargs):
        collector = TestEventCollector()
        
        try:
            # Call original function
            result = await original_func(*args, **kwargs)
            
            # If result is an async iterator, collect events
            if hasattr(result, '__aiter__'):
                events = await collector.collect_events_with_validation(
                    result, 
                    test_name=original_func.__name__
                )
                return events
            
            return result
            
        except Exception as e:
            # Enhanced error reporting
            print(f"   ❌ Test function {original_func.__name__} failed: {type(e).__name__}: {str(e)}")
            traceback.print_exc()
            raise
    
    return wrapper


# Utility functions for improved testing
async def run_agent_test_with_validation(
    agent,
    input_message: str,
    test_name: str,
    expected_events: Optional[int] = None,
    expected_tools: Optional[List[str]] = None,
    should_fail: bool = False
) -> TestResult:
    """
    Run an agent test with comprehensive validation.
    """
    framework = ImprovedTestFramework()
    
    async def agent_test():
        collector = TestEventCollector()
        
        events = await collector.collect_events_with_validation(
            agent.run(input=input_message, stream=True, verbose=True),
            test_name=test_name
        )
        
        # Additional validations
        if expected_events and len(events) < expected_events:
            raise AssertionError(f"Expected at least {expected_events} events, got {len(events)}")
        
        if expected_tools:
            event_content = ' '.join(str(e.content) for e in events)
            for tool in expected_tools:
                if tool.lower() not in event_content.lower():
                    raise AssertionError(f"Expected tool '{tool}' to be called, but not found in events")
        
        return events
    
    return await framework.run_test(test_name, agent_test)


async def validate_conversation_memory(
    agent,
    conversation_turns: List[str],
    max_expected_history: int = 20
) -> TestResult:
    """
    Validate conversation memory management.
    """
    framework = ImprovedTestFramework()
    
    async def memory_test():
        collector = TestEventCollector()
        all_events = []
        
        for i, turn in enumerate(conversation_turns):
            events = await collector.collect_events_with_validation(
                agent.run(input=turn, stream=False, verbose=False),
                test_name=f"conversation_turn_{i+1}"
            )
            all_events.extend(events)
            
            # Check memory usage (this should be implemented in Agent class)
            if hasattr(agent, 'conversation_history'):
                history_length = len(agent.conversation_history)
                if history_length > max_expected_history:
                    raise AssertionError(
                        f"Conversation history should be managed (got {history_length}, expected ≤{max_expected_history})"
                    )
        
        return all_events
    
    return await framework.run_test("conversation_memory_validation", memory_test)


# Export main classes and functions
__all__ = [
    "ImprovedTestFramework",
    "TestResult", 
    "TestEventCollector",
    "create_test_function_wrapper",
    "run_agent_test_with_validation",
    "validate_conversation_memory"
] 