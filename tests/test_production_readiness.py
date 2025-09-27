#!/usr/bin/env python3
"""
Production Readiness Tests for AgentFlow

This module provides comprehensive production readiness validation that goes beyond
basic test passing to ensure the framework is actually working correctly and is
ready for production use.

Key Features:
1. Framework health validation
2. Business logic correctness validation
3. Performance and reliability testing
4. Error handling validation
5. Integration testing
6. Mock vs real consistency validation
7. Production scenario testing

The goal is to answer: "Is this framework actually working and ready for production?"
NOT just "Did the tests pass?"
"""

import asyncio
import logging
import os
import sys
import time
from dataclasses import dataclass
from enum import Enum

# Load environment variables from .env file
from dotenv import load_dotenv

load_dotenv()

# Add parent directory to path for imports
current_dir = os.path.dirname(os.path.abspath(__file__))
parent_dir = os.path.dirname(current_dir)
if parent_dir not in sys.path:
    sys.path.insert(0, parent_dir)

# Framework imports
from framework.agents.agent import Agent
from framework.decorators.tool import tool
from framework.models.executable import EventType

# Mark all tests in this module
pytestmark = [
    pytest.mark.critical,
    pytest.mark.mock_only,
    pytest.mark.real_api,
    pytest.mark.streaming,
]

# ========================================
# PRODUCTION READINESS MODELS
# ========================================


class ReadinessLevel(Enum):
    """Production readiness levels."""

    PRODUCTION_READY = "production_ready"
    STAGING_READY = "staging_ready"
    DEVELOPMENT_ONLY = "development_only"
    NOT_READY = "not_ready"


@dataclass
class ReadinessCheck:
    """Individual readiness check result."""

    name: str
    passed: bool
    critical: bool
    details: str
    execution_time: float
    error_message: str | None = None


@dataclass
class ReadinessReport:
    """Comprehensive readiness report."""

    overall_level: ReadinessLevel
    total_checks: int
    passed_checks: int
    critical_failures: int
    total_time: float
    checks: list[ReadinessCheck]
    summary: str
    recommendations: list[str]


class ProductionReadinessValidator:
    """
    Comprehensive production readiness validator.

    This validator performs deep validation of framework functionality,
    business logic correctness, and production-grade requirements.
    """

    def __init__(self):
        self.checks: list[ReadinessCheck] = []
        self.start_time = time.time()
        self.created_agents: list[str] = []  # Track created agents for cleanup

        # Setup logging
        logging.basicConfig(level=logging.INFO)
        self.logger = logging.getLogger(__name__)

    def cleanup_test_agents(self):
        """Clean up agents created during testing to prevent interference with other tests."""
        try:
            from main import agent_registry

            # Clear the entire registry to ensure clean state
            agent_registry.clear()

            # Also clear any services that might have been registered
            from framework.services import ServiceRegistry

            ServiceRegistry.clear()

            self.logger.info(
                "Cleaned up test environment - cleared agent registry and services"
            )

        except Exception as e:
            self.logger.warning(f"Error during cleanup: {e}")

    async def run_all_checks(self) -> ReadinessReport:
        """Run all production readiness checks."""
        self.logger.info("Starting production readiness validation")

        try:
            # Core framework checks
            await self._check_framework_health()
            await self._check_core_functionality()
            await self._check_business_logic()
            await self._check_error_handling()
            await self._check_performance()
            await self._check_integration()
            await self._check_production_scenarios()

        finally:
            # Always clean up after tests, even if they fail
            self.cleanup_test_agents()

        # Generate report
        return self._generate_report()

    async def _check_framework_health(self):
        """Check basic framework health."""
        start_time = time.time()

        try:
            # Test basic agent creation
            agent = Agent(name="HealthCheckAgent", description="Basic health check")

            # Test tool registration
            @tool
            def health_check_tool(message: str) -> str:
                return f"Health check: {message}"

            agent.register_tool(health_check_tool._tool)

            # Test basic execution
            events = []
            async for event in agent.run(
                input="Health check", stream=False, verbose=False
            ):
                events.append(event)

            # Validate events
            if len(events) == 0:
                raise ValueError("No events received from basic agent execution")

            # Check for error events
            error_events = [e for e in events if e.type == EventType.ERROR]
            if error_events:
                raise ValueError(
                    f"Error events detected: {[str(e.content) for e in error_events]}"
                )

            self.checks.append(
                ReadinessCheck(
                    name="Framework Health",
                    passed=True,
                    critical=True,
                    details="Basic framework components working correctly",
                    execution_time=time.time() - start_time,
                )
            )

        except Exception as e:
            self.checks.append(
                ReadinessCheck(
                    name="Framework Health",
                    passed=False,
                    critical=True,
                    details="Framework health check failed",
                    execution_time=time.time() - start_time,
                    error_message=str(e),
                )
            )

    async def _check_core_functionality(self):
        """Check core framework functionality."""
        start_time = time.time()

        try:
            # Test tool calling
            @tool
            def core_test_tool(operation: str, value: int) -> str:
                if operation == "double":
                    return f"Result: {value * 2}"
                elif operation == "square":
                    return f"Result: {value ** 2}"
                else:
                    return f"Unknown operation: {operation}"

            agent = Agent(name="CoreTestAgent", description="Core functionality test")
            agent.register_tool(core_test_tool._tool)

            # Test with specific input
            events = []
            async for event in agent.run(
                input="Use the core_test_tool to double the number 5",
                stream=True,
                verbose=True,
            ):
                events.append(event)

            # Validate tool was called correctly by looking for START events
            tool_called = False
            correct_result = False

            for event in events:
                # Check for tool START event (indicates tool was called)
                if (
                    event.type == EventType.START
                    and hasattr(event, "content")
                    and isinstance(event.content, dict)
                    and event.content.get("name") == "core_test_tool"
                ):
                    tool_called = True

                # Check for correct result in any delta content
                if event.type == EventType.DELTA and event.content:
                    content_str = str(event.content)
                    if "10" in content_str:
                        correct_result = True

            if not tool_called:
                raise ValueError("Tool was not called by LLM")

            if not correct_result:
                raise ValueError("Tool did not produce correct result")

            self.checks.append(
                ReadinessCheck(
                    name="Core Functionality",
                    passed=True,
                    critical=True,
                    details="Tool calling and execution working correctly",
                    execution_time=time.time() - start_time,
                )
            )

        except Exception as e:
            self.checks.append(
                ReadinessCheck(
                    name="Core Functionality",
                    passed=False,
                    critical=True,
                    details="Core functionality check failed",
                    execution_time=time.time() - start_time,
                    error_message=str(e),
                )
            )

    async def _check_business_logic(self):
        """Check business logic correctness."""
        start_time = time.time()

        try:
            # Test mathematical operations
            @tool
            def math_tool(operation: str, a: float, b: float) -> str:
                if operation == "add":
                    return f"The sum is {a + b}"
                elif operation == "multiply":
                    return f"The product is {a * b}"
                else:
                    return f"Unknown operation: {operation}"

            agent = Agent(name="MathTestAgent", description="Mathematical testing")
            agent.register_tool(math_tool._tool)

            # Test specific calculations
            test_cases = [
                ("Calculate 15 + 27 using math_tool", "42"),
                ("Calculate 6 * 7 using math_tool", "42"),
            ]

            for test_input, expected in test_cases:
                events = []
                async for event in agent.run(
                    input=test_input, stream=True, verbose=True
                ):
                    events.append(event)

                # Check for tool usage and correct result
                tool_called = False
                found_result = False

                for event in events:
                    # Check for tool START event
                    if (
                        event.type == EventType.START
                        and hasattr(event, "content")
                        and isinstance(event.content, dict)
                        and event.content.get("name") == "math_tool"
                    ):
                        tool_called = True

                    # Check for correct result
                    if event.type == EventType.DELTA and event.content:
                        content_str = str(event.content)
                        if expected in content_str:
                            found_result = True

                if not tool_called:
                    raise ValueError(f"Tool was not called for {test_input}")

                if not found_result:
                    raise ValueError(
                        f"Incorrect result for {test_input}, expected {expected}"
                    )

            self.checks.append(
                ReadinessCheck(
                    name="Business Logic",
                    passed=True,
                    critical=True,
                    details="Mathematical operations producing correct results",
                    execution_time=time.time() - start_time,
                )
            )

        except Exception as e:
            self.checks.append(
                ReadinessCheck(
                    name="Business Logic",
                    passed=False,
                    critical=True,
                    details="Business logic validation failed",
                    execution_time=time.time() - start_time,
                    error_message=str(e),
                )
            )

    async def _check_error_handling(self):
        """Check error handling capabilities."""
        start_time = time.time()

        try:
            # Test error handling with a tool that can fail
            @tool
            def error_test_tool(action: str) -> str:
                if action == "fail":
                    raise ValueError("Intentional test failure")
                elif action == "succeed":
                    return "Test successful"
                else:
                    return f"Unknown action: {action}"

            agent = Agent(name="ErrorTestAgent", description="Error handling test")
            agent.register_tool(error_test_tool._tool)

            # Test successful execution first
            events = []
            async for event in agent.run(
                input="Use error_test_tool with action 'succeed'",
                stream=True,
                verbose=True,
            ):
                events.append(event)

            # Check for successful execution
            tool_called = False
            success_found = False

            for event in events:
                # Check for tool START event
                if (
                    event.type == EventType.START
                    and hasattr(event, "content")
                    and isinstance(event.content, dict)
                    and event.content.get("name") == "error_test_tool"
                ):
                    tool_called = True

                # Check for success response
                if event.type == EventType.DELTA and event.content:
                    content_str = str(event.content)
                    if "successful" in content_str.lower():
                        success_found = True

            if not tool_called:
                raise ValueError("Error test tool was not called")

            if not success_found:
                raise ValueError("Successful execution not found")

            # Test error handling
            error_events = []
            async for event in agent.run(
                input="Use error_test_tool with action 'fail'",
                stream=True,
                verbose=True,
            ):
                error_events.append(event)

            # Check for proper error handling
            error_handled = False
            for event in error_events:
                if event.type == EventType.ERROR:
                    error_handled = True
                    break
                # Also check if agent gracefully handles the error in response
                elif event.type == EventType.DELTA and event.content:
                    content_str = str(event.content)
                    if any(
                        word in content_str.lower()
                        for word in ["error", "fail", "issue", "problem"]
                    ):
                        error_handled = True
                        break

            if not error_handled:
                raise ValueError("Error was not properly handled")

            self.checks.append(
                ReadinessCheck(
                    name="Error Handling",
                    passed=True,
                    critical=False,
                    details="Error handling working correctly - both success and error cases handled",
                    execution_time=time.time() - start_time,
                )
            )

        except Exception as e:
            self.checks.append(
                ReadinessCheck(
                    name="Error Handling",
                    passed=False,
                    critical=False,
                    details="Error handling check failed",
                    execution_time=time.time() - start_time,
                    error_message=str(e),
                )
            )

    async def _check_performance(self):
        """Check performance characteristics."""
        start_time = time.time()

        try:
            agent = Agent(
                name="PerformanceTestAgent", description="Performance testing"
            )

            # Test response time
            perf_start = time.time()
            events = []
            async for event in agent.run(
                input="What is 2+2?", stream=False, verbose=False
            ):
                events.append(event)

            response_time = time.time() - perf_start

            # Performance thresholds
            if response_time > 30:  # 30 seconds max
                raise ValueError(f"Response time too slow: {response_time:.2f}s")

            if len(events) == 0:
                raise ValueError("No events received")

            self.checks.append(
                ReadinessCheck(
                    name="Performance",
                    passed=True,
                    critical=False,
                    details=f"Response time: {response_time:.2f}s",
                    execution_time=time.time() - start_time,
                )
            )

        except Exception as e:
            self.checks.append(
                ReadinessCheck(
                    name="Performance",
                    passed=False,
                    critical=False,
                    details="Performance check failed",
                    execution_time=time.time() - start_time,
                    error_message=str(e),
                )
            )

    async def _check_integration(self):
        """Check integration capabilities."""
        start_time = time.time()

        try:
            # Test multiple tool integration
            @tool
            def integration_tool_a(data: str) -> str:
                return f"Processed by A: {data}"

            @tool
            def integration_tool_b(data: str) -> str:
                return f"Processed by B: {data}"

            agent = Agent(
                name="IntegrationTestAgent", description="Integration testing"
            )
            agent.register_tool(integration_tool_a._tool)
            agent.register_tool(integration_tool_b._tool)

            # Test tool coordination
            events = []
            async for event in agent.run(
                input="Process 'test data' with both integration tools",
                stream=True,
                verbose=True,
            ):
                events.append(event)

            # Check for tool usage by looking for START events
            tools_called = set()
            for event in events:
                if (
                    event.type == EventType.START
                    and hasattr(event, "content")
                    and isinstance(event.content, dict)
                    and event.content.get("name")
                    in ["integration_tool_a", "integration_tool_b"]
                ):
                    tools_called.add(event.content.get("name"))

            if len(tools_called) == 0:
                raise ValueError("No tools were called")

            self.checks.append(
                ReadinessCheck(
                    name="Integration",
                    passed=True,
                    critical=False,
                    details=f"Successfully called {len(tools_called)} tools: {', '.join(tools_called)}",
                    execution_time=time.time() - start_time,
                )
            )

        except Exception as e:
            self.checks.append(
                ReadinessCheck(
                    name="Integration",
                    passed=False,
                    critical=False,
                    details="Integration check failed",
                    execution_time=time.time() - start_time,
                    error_message=str(e),
                )
            )

    async def _check_production_scenarios(self):
        """Check production-like scenarios."""
        start_time = time.time()

        try:
            # Test realistic scenario
            @tool
            def data_processor(data: str, format_type: str = "json") -> str:
                if format_type == "json":
                    return f'{{"processed": "{data}", "timestamp": "2024-01-01T00:00:00Z"}}'
                else:
                    return f"Processed: {data}"

            agent = Agent(
                name="ProductionTestAgent", description="Production scenario testing"
            )
            agent.register_tool(data_processor._tool)

            # Test complex scenario
            events = []
            async for event in agent.run(
                input="Process the data 'user_input_123' and format it as JSON",
                stream=True,
                verbose=True,
            ):
                events.append(event)

            # Check for tool usage and proper JSON response
            tool_called = False
            json_found = False

            for event in events:
                # Check for tool START event
                if (
                    event.type == EventType.START
                    and hasattr(event, "content")
                    and isinstance(event.content, dict)
                    and event.content.get("name") == "data_processor"
                ):
                    tool_called = True

                # Check for JSON response
                if event.type == EventType.DELTA and event.content:
                    content_str = str(event.content)
                    if "user_input_123" in content_str and "timestamp" in content_str:
                        json_found = True

            if not tool_called:
                raise ValueError("Tool was not called")

            if not json_found:
                raise ValueError("JSON processing not found")

            self.checks.append(
                ReadinessCheck(
                    name="Production Scenarios",
                    passed=True,
                    critical=False,
                    details="Production-like scenarios working correctly",
                    execution_time=time.time() - start_time,
                )
            )

        except Exception as e:
            self.checks.append(
                ReadinessCheck(
                    name="Production Scenarios",
                    passed=False,
                    critical=False,
                    details="Production scenario check failed",
                    execution_time=time.time() - start_time,
                    error_message=str(e),
                )
            )

    def _generate_report(self) -> ReadinessReport:
        """Generate comprehensive readiness report."""
        total_time = time.time() - self.start_time

        passed_checks = sum(1 for check in self.checks if check.passed)
        critical_failures = sum(
            1 for check in self.checks if not check.passed and check.critical
        )

        # Determine overall readiness level
        if critical_failures > 0:
            level = ReadinessLevel.NOT_READY
        elif passed_checks == len(self.checks):
            level = ReadinessLevel.PRODUCTION_READY
        elif passed_checks >= len(self.checks) * 0.8:
            level = ReadinessLevel.STAGING_READY
        else:
            level = ReadinessLevel.DEVELOPMENT_ONLY

        # Generate summary
        summary = f"Framework readiness: {level.value.upper()}\n"
        summary += (
            f"Passed {passed_checks}/{len(self.checks)} checks in {total_time:.2f}s\n"
        )

        if critical_failures > 0:
            summary += (
                f"CRITICAL: {critical_failures} critical failures must be fixed\n"
            )

        # Generate recommendations
        recommendations = []

        if critical_failures > 0:
            recommendations.append(
                "Fix all critical failures before production deployment"
            )

        failed_checks = [check for check in self.checks if not check.passed]
        if failed_checks:
            recommendations.append("Review and fix failed checks")

        if level == ReadinessLevel.PRODUCTION_READY:
            recommendations.append("Framework is ready for production deployment")
        elif level == ReadinessLevel.STAGING_READY:
            recommendations.append("Framework is ready for staging environment testing")
        else:
            recommendations.append(
                "Framework needs additional development before production use"
            )

        return ReadinessReport(
            overall_level=level,
            total_checks=len(self.checks),
            passed_checks=passed_checks,
            critical_failures=critical_failures,
            total_time=total_time,
            checks=self.checks,
            summary=summary,
            recommendations=recommendations,
        )


# ========================================
# MAIN EXECUTION
# ========================================


async def main():
    """Run production readiness validation."""
    print("🚀 AgentFlow Production Readiness Validation")
    print("=" * 80)

    # Check for OpenAI API key
    if not os.getenv("OPENAI_API_KEY"):
        print("⚠️  OPENAI_API_KEY not found - some tests may use mock services")

    validator = ProductionReadinessValidator()
    report = await validator.run_all_checks()

    # Print report
    print("\n" + "=" * 80)
    print("PRODUCTION READINESS REPORT")
    print("=" * 80)

    print(f"Overall Level: {report.overall_level.value.upper()}")
    print(f"Total Checks: {report.total_checks}")
    print(f"Passed: {report.passed_checks}")
    print(f"Critical Failures: {report.critical_failures}")
    print(f"Execution Time: {report.total_time:.2f}s")

    print("\nDetailed Results:")
    for check in report.checks:
        status = "✅ PASS" if check.passed else "❌ FAIL"
        critical = " (CRITICAL)" if check.critical else ""
        print(f"  {status} {check.name}{critical} - {check.details}")
        if check.error_message:
            print(f"    Error: {check.error_message}")

    print("\nRecommendations:")
    for rec in report.recommendations:
        print(f"  • {rec}")

    print("\n" + "=" * 80)

    # Return appropriate exit code
    if report.overall_level == ReadinessLevel.NOT_READY:
        print("🔴 FRAMEWORK NOT READY FOR PRODUCTION")
        return False
    elif report.overall_level == ReadinessLevel.PRODUCTION_READY:
        print("🟢 FRAMEWORK READY FOR PRODUCTION")
        return True
    else:
        print("🟡 FRAMEWORK NEEDS ADDITIONAL VALIDATION")
        return False


if __name__ == "__main__":
    success = asyncio.run(main())
    sys.exit(0 if success else 1)
