#!/usr/bin/env python3
"""
Rigorous Test Runner for AgentFlow

This test runner addresses the critical issue of false positive test results
by implementing comprehensive logging and validation that can detect when
tests claim to pass but actually have underlying failures.

Key Features:
1. Comprehensive output logging to files
2. Rigorous result validation that checks actual functionality
3. Error pattern detection that can't be fooled by mock responses
4. Business logic validation for mathematical operations
5. Content quality assessment
6. Performance monitoring
7. Detailed failure analysis

The goal is to build a test suite that tells us whether the underlying 
codebase is working, error-free, and production ready - NOT just a test 
suite that passes.
"""

import asyncio
import subprocess
import sys
import os
import time
import json
import re
from pathlib import Path
from typing import Dict, List, Any, Optional, Union
from dataclasses import dataclass
from enum import Enum
import logging
from datetime import datetime

# ========================================
# CONFIGURATION
# ========================================

class TestSeverity(Enum):
    CRITICAL = "critical"
    ERROR = "error"
    WARNING = "warning"
    INFO = "info"

@dataclass
class TestResult:
    name: str
    passed: bool
    execution_time: float
    output: str
    error_output: str
    validation_errors: List[str]
    business_logic_errors: List[str]
    performance_issues: List[str]
    severity: TestSeverity
    
    def is_actually_successful(self) -> bool:
        """Determine if test actually succeeded (not just claimed to)."""
        return (
            self.passed and
            len(self.validation_errors) == 0 and
            len(self.business_logic_errors) == 0 and
            self.severity != TestSeverity.CRITICAL
        )

class RigorousTestRunner:
    """
    Rigorous test runner that can detect false positives and validate
    actual functionality rather than just test completion.
    """
    
    def __init__(self, output_dir: str = "test_logs"):
        self.output_dir = Path(output_dir)
        self.output_dir.mkdir(exist_ok=True)
        
        # Clear old logs
        for log_file in self.output_dir.glob("*.log"):
            log_file.unlink()
        
        self.results: List[TestResult] = []
        self.start_time = time.time()
        
        # Critical patterns that indicate real failures
        self.critical_failure_patterns = [
            r"LLM service not available",
            r"ServiceUnavailableError",
            r"OpenAI API error",
            r"Authentication failed",
            r"Rate limit exceeded",
            r"Connection.*failed",
            r"Timeout.*exceeded",
            r"Tool.*execution failed",
            r"Parameter validation failed",
            r"Schema.*validation.*failed",
            r"AssertionError",
            r"TypeError.*missing.*required",
            r"ValueError.*invalid.*parameter",
            r"KeyError.*required.*field",
            r"ImportError",
            r"ModuleNotFoundError",
            r"AttributeError.*has no attribute",
            r"NameError.*not defined",
            r"SyntaxError",
            r"IndentationError",
            r"UnboundLocalError",
            r"RecursionError",
            r"MemoryError",
            r"OSError.*No such file",
            r"PermissionError",
            r"FileNotFoundError",
            r"JSONDecodeError",
            r"pydantic.*ValidationError",
            r"Field required",
            r"Input should be",
            r"Extra inputs are not permitted",
            # Framework-specific failures
            r"No capability events received",
            r"Capabilities failed",
            r"Agent capabilities.*failed",
            r"Sub-agent.*failed",
            r"Tool calling.*failed",
            r"Streaming.*failed",
            r"Event sequence.*invalid",
            r"Business logic.*failed",
            r"Mathematical validation.*failed",
            r"Content quality.*failed",
            r"Production readiness.*failed",
            # Test execution failures
            r"FAILED TESTS:",
            r"❌.*failed:",
            r"Critical error detected",
            r"Framework not ready",
            r"Production not ready",
            r"Test suite failed",
            r"Validation failed",
            r"Exception.*never retrieved",
            r"Task exception.*never retrieved",
        ]
        
        # Business logic validation patterns
        self.business_logic_patterns = {
            "mathematics": {
                "15 + 27": [42, "42", "forty-two"],
                "5 + 3": [8, "8", "eight"],
                "10 * 5": [50, "50", "fifty"],
                "15 * 23": [345, "345"],
                "20 / 4": [5, "5", "five"],
                "100 - 30": [70, "70", "seventy"],
                "2 + 2": [4, "4", "four"],
                "10 + 5": [15, "15", "fifteen"],
                "25 + 17": [42, "42", "forty-two"],
            },
            "tool_calling": {
                "calculator": ["calculator", "calculate", "math", "computation"],
                "weather": ["weather", "temperature", "forecast"],
                "analyzer": ["analyze", "analysis", "data"],
                "tool_call": ["tool", "function", "call"],
                "function_calling": ["function", "calling", "invoke"],
            },
            "streaming": {
                "delta_events": ["delta", "streaming", "chunk", "token"],
                "event_sequence": ["start", "delta", "end"],
                "stream_mode": ["stream", "verbose", "event"],
            },
            "capabilities": {
                "planning": ["plan", "planning", "strategy"],
                "reasoning": ["reason", "reasoning", "logic"],
                "reflection": ["reflect", "reflection", "analysis"],
                "retrieval": ["retrieve", "retrieval", "search"],
            },
            "agent_behavior": {
                "conversation": ["conversation", "chat", "dialogue"],
                "delegation": ["delegate", "sub-agent", "sub_agent"],
                "coordination": ["coordinate", "orchestrate", "manage"],
            }
        }
        
        # Performance thresholds
        self.performance_thresholds = {
            "basic_conversation": 30.0,  # seconds
            "tool_calling": 45.0,
            "streaming": 60.0,
            "error_handling": 30.0,
            "capabilities": 60.0,
            "integration": 90.0,
        }
        
        # Setup logging
        self.setup_logging()
    
    def setup_logging(self):
        """Setup comprehensive logging."""
        log_file = self.output_dir / "rigorous_test_runner.log"
        
        logging.basicConfig(
            level=logging.DEBUG,
            format='%(asctime)s - %(levelname)s - %(message)s',
            handlers=[
                logging.FileHandler(log_file),
                logging.StreamHandler(sys.stdout)
            ]
        )
        
        self.logger = logging.getLogger(__name__)
        self.logger.info("Rigorous Test Runner initialized")
        self.logger.info(f"Output directory: {self.output_dir}")
    
    def run_test_with_logging(self, test_name: str, test_command: List[str]) -> TestResult:
        """Run a test with comprehensive logging and validation."""
        self.logger.info(f"Starting test: {test_name}")
        
        # Prepare log files
        stdout_log = self.output_dir / f"{test_name}_stdout.log"
        stderr_log = self.output_dir / f"{test_name}_stderr.log"
        
        start_time = time.time()
        
        try:
            # Run the test with full output capture
            result = subprocess.run(
                test_command,
                capture_output=True,
                text=True,
                timeout=300,  # 5 minute timeout
                cwd=Path(__file__).parent.parent  # Run from agentflow directory
            )
            
            execution_time = time.time() - start_time
            
            # Write output to log files
            with open(stdout_log, 'w') as f:
                f.write(result.stdout)
            
            with open(stderr_log, 'w') as f:
                f.write(result.stderr)
            
            # Validate the results
            validation_errors = self.validate_output(result.stdout, result.stderr, test_name)
            business_logic_errors = self.validate_business_logic(result.stdout, test_name)
            performance_issues = self.validate_performance(execution_time, test_name)
            
            # Determine severity
            severity = self.determine_severity(validation_errors, business_logic_errors, performance_issues)
            
            # Create result
            test_result = TestResult(
                name=test_name,
                passed=result.returncode == 0,
                execution_time=execution_time,
                output=result.stdout,
                error_output=result.stderr,
                validation_errors=validation_errors,
                business_logic_errors=business_logic_errors,
                performance_issues=performance_issues,
                severity=severity
            )
            
            self.results.append(test_result)
            
            # Log detailed analysis
            self.log_test_analysis(test_result)
            
            return test_result
            
        except subprocess.TimeoutExpired:
            execution_time = time.time() - start_time
            self.logger.error(f"Test {test_name} timed out after {execution_time:.1f}s")
            
            test_result = TestResult(
                name=test_name,
                passed=False,
                execution_time=execution_time,
                output="",
                error_output="Test timed out",
                validation_errors=["Test execution timed out"],
                business_logic_errors=[],
                performance_issues=[f"Execution time exceeded 300s: {execution_time:.1f}s"],
                severity=TestSeverity.CRITICAL
            )
            
            self.results.append(test_result)
            return test_result
            
        except Exception as e:
            execution_time = time.time() - start_time
            self.logger.error(f"Test {test_name} failed with exception: {e}")
            
            test_result = TestResult(
                name=test_name,
                passed=False,
                execution_time=execution_time,
                output="",
                error_output=str(e),
                validation_errors=[f"Test execution failed: {e}"],
                business_logic_errors=[],
                performance_issues=[],
                severity=TestSeverity.CRITICAL
            )
            
            self.results.append(test_result)
            return test_result
    
    def validate_output(self, stdout: str, stderr: str, test_name: str) -> List[str]:
        """Validate test output for critical errors and framework issues."""
        errors = []
        
        # Combine stdout and stderr for comprehensive analysis
        full_output = stdout + "\n" + stderr
        
        # Check for critical failure patterns
        for pattern in self.critical_failure_patterns:
            matches = re.findall(pattern, full_output, re.IGNORECASE | re.MULTILINE)
            if matches:
                errors.append(f"Critical pattern '{pattern}' found: {matches}")
        
        # Framework health validation
        framework_errors = self.validate_framework_health(full_output, test_name)
        errors.extend(framework_errors)
        
        # Test completion quality validation
        completion_errors = self.validate_test_completion(full_output, test_name)
        errors.extend(completion_errors)
        
        # Agent capabilities validation
        capability_errors = self.validate_agent_capabilities(full_output)
        errors.extend(capability_errors)
        
        # Check for Python exception tracebacks
        if "Traceback (most recent call last):" in full_output:
            errors.append("Python exception traceback found in output")
        
        # Check for specific test failure patterns
        failure_patterns = [
            r"❌.*failed:",
            r"FAILED:\s*[1-9]\d*",  # Only match FAILED: with actual failure count > 0
            r"Failed:\s*[1-9]\d*",  # Only match Failed: with actual failure count > 0
            r"ERROR:",
            r"CRITICAL:",
            r"Test.*failed",
            r"Assertion.*failed",
            r"Validation.*failed",
        ]
        
        for pattern in failure_patterns:
            matches = re.findall(pattern, full_output, re.IGNORECASE)
            if matches:
                errors.append(f"Test failure detected: {' '.join(matches)}")
        
        return errors
    
    def validate_business_logic(self, output: str, test_name: str) -> List[str]:
        """Validate actual business logic functionality."""
        errors = []
        
        # Mathematical validation
        if "calculator" in test_name.lower() or "math" in test_name.lower():
            errors.extend(self.validate_mathematical_operations(output))
        
        # Tool calling validation
        if "tool" in test_name.lower():
            errors.extend(self.validate_tool_calling(output))
        
        # Streaming validation
        if "stream" in test_name.lower():
            errors.extend(self.validate_streaming_behavior(output))
        
        # Agent capability validation
        if "capability" in test_name.lower() or "agent" in test_name.lower():
            errors.extend(self.validate_agent_capabilities(output))
        
        return errors
    
    def validate_mathematical_operations(self, output: str) -> List[str]:
        """Validate mathematical operations produce correct results."""
        errors = []
        
        for expression, expected_results in self.business_logic_patterns["mathematics"].items():
            if any(term in output for term in expression.split()):
                # Check if any expected result is present
                found_result = False
                for expected in expected_results:
                    if str(expected) in output:
                        found_result = True
                        break
                
                if not found_result:
                    errors.append(f"Mathematical operation '{expression}' did not produce expected result {expected_results}")
        
        return errors
    
    def validate_tool_calling(self, output: str) -> List[str]:
        """Validate tool calling functionality."""
        errors = []
        
        # Check for tool call indicators
        tool_indicators = ["tool_calls", "function_call", "calling tool", "using tool"]
        if not any(indicator in output.lower() for indicator in tool_indicators):
            errors.append("No evidence of tool calling in output")
        
        # Check for tool execution results
        if "result" not in output.lower() and "response" not in output.lower():
            errors.append("No tool execution results found in output")
        
        return errors
    
    def validate_streaming_behavior(self, output: str) -> List[str]:
        """Validate streaming behavior."""
        errors = []
        
        # Check for streaming indicators
        streaming_indicators = ["delta", "chunk", "streaming", "token"]
        if not any(indicator in output.lower() for indicator in streaming_indicators):
            errors.append("No evidence of streaming behavior in output")
        
        # Check for event sequence
        if "start" not in output.lower() or "end" not in output.lower():
            errors.append("Missing expected event sequence for streaming")
        
        return errors
    
    def validate_agent_capabilities(self, output: str) -> List[str]:
        """Validate agent capabilities are working correctly."""
        errors = []
        
        # Check for capability test failures
        if "No capability events received" in output:
            errors.append("Agent capabilities test failed - no events received")
        
        if "Capabilities failed" in output:
            errors.append("Agent capabilities test explicitly failed")
        
        # Check for specific capability mentions
        capabilities = ["planning", "reasoning", "reflection", "retrieval"]
        for capability in capabilities:
            if f"{capability}.*failed" in output.lower():
                errors.append(f"Agent {capability} capability failed")
        
        return errors
    
    def validate_performance(self, execution_time: float, test_name: str) -> List[str]:
        """Validate performance characteristics."""
        issues = []
        
        # Find applicable threshold
        threshold = None
        for test_type, time_limit in self.performance_thresholds.items():
            if test_type in test_name.lower():
                threshold = time_limit
                break
        
        if threshold and execution_time > threshold:
            issues.append(f"Performance issue: {execution_time:.1f}s > {threshold}s threshold")
        
        # General performance check
        if execution_time > 120:  # 2 minutes
            issues.append(f"General performance concern: {execution_time:.1f}s execution time")
        
        return issues
    
    def validate_framework_health(self, output: str, test_name: str) -> List[str]:
        """Comprehensive framework health validation."""
        errors = []
        
        # Check for Python exceptions that indicate framework issues
        if "UnboundLocalError" in output:
            errors.append("Framework has UnboundLocalError - variable scope issue")
        
        if "Task exception was never retrieved" in output:
            errors.append("Framework has unhandled async task exceptions")
        
        # Check for framework component failures
        component_patterns = {
            "agent_creation": r"Agent.*creation.*failed",
            "tool_registration": r"Tool.*registration.*failed",
            "sub_agent_setup": r"Sub-agent.*setup.*failed",
            "event_streaming": r"Event.*streaming.*failed",
            "llm_service": r"LLM.*service.*failed",
            "memory_management": r"Memory.*management.*failed",
        }
        
        for component, pattern in component_patterns.items():
            if re.search(pattern, output, re.IGNORECASE):
                errors.append(f"Framework component failure: {component}")
        
        # Check for production readiness indicators
        if "Framework not ready" in output:
            errors.append("Framework explicitly marked as not ready for production")
        
        if "Critical error detected" in output:
            errors.append("Critical error detected in framework execution")
        
        # Validate test-specific requirements
        if "real" in test_name.lower():
            # Real tests should have actual OpenAI interactions
            if "OpenAI" not in output and "gpt-" not in output:
                errors.append("Real test should show evidence of OpenAI API usage")
        
        if "capabilities" in test_name.lower():
            # Capability tests should show evidence of capability usage
            if not any(cap in output.lower() for cap in ["plan", "reason", "reflect", "retrieve"]):
                errors.append("Capability test should show evidence of capability usage")
        
        return errors
    
    def validate_test_completion(self, output: str, test_name: str) -> List[str]:
        """Validate that the test actually completed successfully."""
        errors = []
        
        # Check for final success indicators
        success_indicators = [
            "ALL FAST TESTS PASSED!",
            "ALL TESTS PASSED!",
            "Test suite completed successfully",
            "🎉 ALL.*TESTS.*PASSED",
            "Success Rate: 100.0%"
        ]
        
        # Check for final failure indicators
        failure_indicators = [
            "CRITICAL.*FAILURE",
            "FRAMEWORK.*NOT.*READY",
            "Tests failed",
            "Error Count: [1-9]",
            r"Failed:\s*[1-9]\d*"  # Only match Failed: with actual failure count > 0
        ]
        
        # Look for success indicators first
        has_success = False
        for pattern in success_indicators:
            if re.search(pattern, output, re.IGNORECASE):
                has_success = True
                break
        
        # Only check for failures if no clear success found
        if not has_success:
            for pattern in failure_indicators:
                if re.search(pattern, output, re.IGNORECASE):
                    errors.append(f"Test completion failure: {pattern}")
                    break
        
        # Check for specific test result patterns
        if "Total Tests:" in output and "Passed:" in output:
            # Extract test statistics
            total_match = re.search(r"Total Tests:\s*(\d+)", output)
            passed_match = re.search(r"Passed:\s*(\d+)", output)
            failed_match = re.search(r"Failed:\s*(\d+)", output)
            
            if total_match and passed_match:
                total = int(total_match.group(1))
                passed = int(passed_match.group(1))
                failed = int(failed_match.group(1)) if failed_match else 0
                
                if passed == total and failed == 0:
                    # Clear success case
                    return []
                elif failed > 0:
                    errors.append(f"Test failures detected: {failed} out of {total} tests failed")
        
        return errors
    
    def determine_severity(self, validation_errors: List[str], business_logic_errors: List[str], 
                          performance_issues: List[str]) -> TestSeverity:
        """Determine the severity level of issues found."""
        if validation_errors:
            return TestSeverity.CRITICAL
        elif business_logic_errors:
            return TestSeverity.ERROR
        elif performance_issues:
            return TestSeverity.WARNING
        else:
            return TestSeverity.INFO
    
    def log_test_analysis(self, result: TestResult):
        """Log detailed test analysis."""
        self.logger.info(f"Test Analysis: {result.name}")
        self.logger.info(f"  Passed: {result.passed}")
        self.logger.info(f"  Actually Successful: {result.is_actually_successful()}")
        self.logger.info(f"  Execution Time: {result.execution_time:.1f}s")
        self.logger.info(f"  Severity: {result.severity.value}")
        
        if result.validation_errors:
            self.logger.error(f"  Validation Errors: {len(result.validation_errors)}")
            for error in result.validation_errors:
                self.logger.error(f"    - {error}")
        
        if result.business_logic_errors:
            self.logger.error(f"  Business Logic Errors: {len(result.business_logic_errors)}")
            for error in result.business_logic_errors:
                self.logger.error(f"    - {error}")
        
        if result.performance_issues:
            self.logger.warning(f"  Performance Issues: {len(result.performance_issues)}")
            for issue in result.performance_issues:
                self.logger.warning(f"    - {issue}")
    
    def run_all_tests(self) -> bool:
        """Run all test categories with rigorous validation."""
        self.logger.info("Starting comprehensive test suite")
        
        # Test configurations with updated paths
        self.test_configs = {
            "mock_integration": {
                "name": "mock_integration", 
                "command": ["python3", "tests/test_integration_mock.py"],
                "timeout": 120,
                "description": "Mock service integration tests"
            },
            "openai_integration": {
                "name": "openai_integration",
                "command": ["python3", "tests/test_integration_openai.py"], 
                "timeout": 180,
                "description": "OpenAI integration tests (fast)"
            },
            "api_comprehensive": {
                "name": "api_comprehensive",
                "command": ["python3", "tests/api/test_api_comprehensive.py"],
                "timeout": 120,
                "description": "Comprehensive API endpoint tests"
            }
        }
        
        # Run each test configuration
        for config in self.test_configs.values():
            self.logger.info(f"Running test configuration: {config['name']}")
            result = self.run_test_with_logging(config["name"], config["command"])
            
            # Stop on critical failures
            if result.severity == TestSeverity.CRITICAL:
                self.logger.critical(f"Critical failure in {config['name']} - stopping test execution")
                break
        
        # Generate comprehensive report
        return self.generate_final_report()
    
    def generate_final_report(self) -> bool:
        """Generate comprehensive final report."""
        total_time = time.time() - self.start_time
        
        # Write detailed report
        report_file = self.output_dir / "comprehensive_test_report.md"
        
        with open(report_file, 'w') as f:
            f.write("# Comprehensive AgentFlow Test Report\\n\\n")
            f.write(f"Generated: {datetime.now().isoformat()}\\n")
            f.write(f"Total Execution Time: {total_time:.1f} seconds\\n\\n")
            
            # Summary statistics
            total_tests = len(self.results)
            passed_tests = sum(1 for r in self.results if r.passed)
            actually_successful = sum(1 for r in self.results if r.is_actually_successful())
            critical_failures = sum(1 for r in self.results if r.severity == TestSeverity.CRITICAL)
            
            f.write("## Summary\\n\\n")
            f.write(f"- Total Tests: {total_tests}\\n")
            f.write(f"- Claimed Passed: {passed_tests}\\n")
            f.write(f"- Actually Successful: {actually_successful}\\n")
            f.write(f"- Critical Failures: {critical_failures}\\n")
            f.write(f"- False Positives: {passed_tests - actually_successful}\\n\\n")
            
            # Detailed results
            f.write("## Detailed Results\\n\\n")
            
            for result in self.results:
                f.write(f"### {result.name}\\n\\n")
                f.write(f"- **Claimed Status**: {'PASSED' if result.passed else 'FAILED'}\\n")
                f.write(f"- **Actual Status**: {'SUCCESS' if result.is_actually_successful() else 'FAILURE'}\\n")
                f.write(f"- **Execution Time**: {result.execution_time:.1f}s\\n")
                f.write(f"- **Severity**: {result.severity.value}\\n")
                
                if result.validation_errors:
                    f.write(f"- **Validation Errors**: {len(result.validation_errors)}\\n")
                    for error in result.validation_errors:
                        f.write(f"  - {error}\\n")
                
                if result.business_logic_errors:
                    f.write(f"- **Business Logic Errors**: {len(result.business_logic_errors)}\\n")
                    for error in result.business_logic_errors:
                        f.write(f"  - {error}\\n")
                
                if result.performance_issues:
                    f.write(f"- **Performance Issues**: {len(result.performance_issues)}\\n")
                    for issue in result.performance_issues:
                        f.write(f"  - {issue}\\n")
                
                f.write("\\n")
            
            # Recommendations
            f.write("## Recommendations\\n\\n")
            
            if critical_failures > 0:
                f.write("🔴 **CRITICAL**: Framework has critical failures that must be addressed before production use.\\n\\n")
            elif actually_successful < total_tests:
                f.write("🟡 **WARNING**: Some tests show false positives. Review business logic validation.\\n\\n")
            else:
                f.write("🟢 **SUCCESS**: All tests passed rigorous validation. Framework appears production-ready.\\n\\n")
        
        # Console output
        self.logger.info("="*80)
        self.logger.info("COMPREHENSIVE TEST REPORT")
        self.logger.info("="*80)
        
        self.logger.info(f"Total Tests: {total_tests}")
        self.logger.info(f"Claimed Passed: {passed_tests}")
        self.logger.info(f"Actually Successful: {actually_successful}")
        self.logger.info(f"Critical Failures: {critical_failures}")
        self.logger.info(f"False Positives: {passed_tests - actually_successful}")
        self.logger.info(f"Total Time: {total_time:.1f}s")
        
        # Overall assessment
        if critical_failures > 0:
            self.logger.critical("🔴 FRAMEWORK NOT READY FOR PRODUCTION")
            self.logger.critical(f"Critical failures detected in {critical_failures} tests")
            return False
        elif actually_successful < total_tests:
            self.logger.warning("🟡 FRAMEWORK HAS ISSUES")
            self.logger.warning(f"False positives detected: {passed_tests - actually_successful}")
            return False
        else:
            self.logger.info("🟢 FRAMEWORK READY FOR PRODUCTION")
            self.logger.info("All tests passed rigorous validation")
            return True

def main():
    """Main execution function."""
    print("🚀 Starting Rigorous AgentFlow Test Suite")
    print("=" * 80)
    print("🎯 Goal: Validate actual functionality, not just test completion")
    print("📋 Features: Comprehensive logging, business logic validation, false positive detection")
    print("⚠️  Warning: This will take 10-15 minutes and generate detailed logs")
    print()
    
    # Create and run test suite
    runner = RigorousTestRunner()
    success = runner.run_all_tests()
    
    print()
    print("📊 Test execution complete. Check test_logs/ directory for detailed analysis.")
    print("📄 Review comprehensive_test_report.md for full results.")
    
    return success

if __name__ == "__main__":
    success = main()
    sys.exit(0 if success else 1) 