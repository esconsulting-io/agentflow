#!/usr/bin/env python3
"""
Enhanced Test Runner with Detailed Failure Reporting and Individual Test Rerun Capability

This enhanced test runner provides:
- Detailed failure information including exact test method, file, and error details
- Ability to rerun specific failed tests
- Better formatted output with clear pass/fail indicators
- Test isolation and proper cleanup
- Performance metrics and timing information
"""

import argparse
import json
import re
import subprocess
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any


@dataclass
class TestResult:
    """Detailed test result information"""

    name: str
    category: str
    command: str
    status: str  # 'PASSED', 'FAILED', 'ERROR', 'SKIPPED'
    exit_code: int
    duration: float
    output: str = ""
    error_output: str = ""
    specific_failures: list[dict[str, Any]] = field(default_factory=list)

    def is_success(self) -> bool:
        return self.status == "PASSED" and self.exit_code == 0


@dataclass
class TestSummary:
    """Overall test run summary"""

    total_tests: int
    passed: int
    failed: int
    errors: int
    skipped: int
    total_duration: float
    results: list[TestResult] = field(default_factory=list)

    @property
    def success_rate(self) -> float:
        if self.total_tests == 0:
            return 0.0
        return (self.passed / self.total_tests) * 100


class EnhancedTestRunner:
    """Enhanced test runner with detailed failure reporting"""

    def __init__(self, verbose: bool = False):
        self.verbose = verbose
        self.results: list[TestResult] = []
        self.start_time = time.time()

        # Test configurations
        self.test_configs = {
            # MOCK TESTS - Fast Development Feedback
            "mock": {
                "name": "Mock Integration Tests",
                "command": "python3 tests/test_integration_mock.py",
                "critical": True,
                "timeout": 60,
            },
            "salesforce": {
                "name": "Salesforce Integration Tests",
                "command": "python3 -m pytest tests/test_salesforce_integration.py -v",
                "critical": False,
                "timeout": 60,
            },
            "core": {
                "name": "Core Framework Tests (Including Nested Tool Events)",
                "command": "python3 -m pytest tests/core/ -v",
                "critical": True,
                "timeout": 240,
            },
            "search": {
                "name": "Search Features Tests",
                "command": "python3 tests/core/test_search_features.py",
                "critical": True,
                "timeout": 60,
            },
            # REAL TESTS - Production Validation (CRITICAL!)
            "real-end-to-end": {
                "name": "Real End-to-End Tests",
                "command": "python3 tests/test_real_end_to_end.py",
                "critical": True,
                "timeout": 180,
            },
            "real-llm": {
                "name": "Real LLM Integration Tests",
                "command": "python3 tests/test_real_llm_integration.py",
                "critical": True,
                "timeout": 60,
            },
            "openai": {
                "name": "Real OpenAI Integration Tests",
                "command": "python3 tests/test_integration_openai.py",
                "critical": True,
                "timeout": 180,
            },
            "production": {
                "name": "Production Readiness Tests",
                "command": "python3 tests/test_production_readiness.py",
                "critical": True,
                "timeout": 60,
            },
            # SERVER TESTS - HTTP Interface Validation
            "api": {
                "name": "API Endpoint Tests",
                "command": "python3 tests/api/test_api_comprehensive.py",
                "critical": True,
                "timeout": 60,
            },
            "kb": {
                "name": "Knowledge Base Search Integration Tests",
                "command": "python3 tests/integration/test_knowledge_base_search_integration.py",
                "critical": True,
                "timeout": 120,
            },
            "capability-override": {
                "name": "Capability Override + Retrieval Flow Tests",
                "command": "python3 tests/api/test_e2e_retrieval_override.py",
                "critical": True,
                "timeout": 60,
            },
            "cancellation-api": {
                "name": "Cancellation API Tests",
                "command": "python3 tests/api/test_cancellation_api.py",
                "critical": True,
                "timeout": 60,
            },
            "cancellation-core": {
                "name": "Core Cancellation Module Tests",
                "command": "python3 -m pytest tests/core/test_cancellation_core.py -v",
                "critical": True,
                "timeout": 30,
            },
            "model-validation": {
                "name": "Model Validation Tests",
                "command": "python3 tests/core/test_model_validation.py",
                "critical": True,
                "timeout": 60,
            },
            "multi-kb-search": {
                "name": "Multi-Knowledge Base Search Tests",
                "command": "python3 tests/core/test_multi_kb_search.py",
                "critical": True,
                "timeout": 120,
            },
            "multi-kb-retrieval": {
                "name": "Multi-KB Retrieval (pytest)",
                "command": "python3 -m pytest tests/core/test_multi_kb_retrieval.py -v",
                "critical": True,
                "timeout": 60,
            },
            # FILE ATTACHMENT TESTS
            "attachments-core": {
                "name": "File Attachments Core Tests",
                "command": "python3 tests/core/test_file_attachments.py",
                "critical": True,
                "timeout": 60,
            },
            "attachments-api": {
                "name": "File Attachments API Tests",
                "command": "python3 tests/api/test_attachments_api.py",
                "critical": True,
                "timeout": 120,
            },
            "universal-attachments-api": {
                "name": "Universal Attachments API Tests",
                "command": "python3 tests/api/test_universal_attachments_api.py",
                "critical": True,
                "timeout": 120,
            },
            # MULTI-KB SPECIALIZED TESTS
            "multi-kb-runner": {
                "name": "Multi-KB Test Runner (Comprehensive)",
                "command": "python3 tests/multi_kb_test_runner.py",
                "critical": True,
                "timeout": 180,
            },
            "multi-kb-quick": {
                "name": "Multi-KB Test Runner (Quick)",
                "command": "python3 tests/multi_kb_test_runner.py --quick",
                "critical": True,
                "timeout": 60,
            },
        }

    def parse_test_output(self, output: str, category: str) -> list[dict[str, Any]]:
        """Parse test output to extract specific failure details"""
        failures = []

        # Different parsing strategies for different test types
        if category == "api":
            # Parse API test failures
            lines = output.split("\n")
            for i, line in enumerate(lines):
                if "❌" in line and "POST" in line:
                    # Extract API failure details
                    match = re.search(
                        r"❌\s+(\w+)\s+([^→]+)→\s+(\d+)\s+\((\d+)ms\)", line
                    )
                    if match:
                        method, endpoint, status_code, duration = match.groups()
                        failure = {
                            "test_method": f"{method} {endpoint.strip()}",
                            "expected": "Success (200)",
                            "actual": f"Status {status_code}",
                            "duration": f"{duration}ms",
                            "line_context": (
                                lines[i - 2 : i + 3] if i >= 2 else lines[: i + 3]
                            ),
                        }
                        failures.append(failure)

        elif category == "salesforce":
            # Parse pytest output for Salesforce tests
            if "FAILED" in output:
                # Extract pytest failure details
                lines = output.split("\n")
                for i, line in enumerate(lines):
                    if "FAILED" in line:
                        failure = {
                            "test_method": (
                                line.split("::")[-1] if "::" in line else line
                            ),
                            "file": line.split("::")[0] if "::" in line else "unknown",
                            "error_context": lines[i : i + 10],
                        }
                        failures.append(failure)

        elif category in ["production", "mock", "openai"]:
            # Parse custom test output
            if "FAILED" in output or "ERROR" in output:
                lines = output.split("\n")
                for i, line in enumerate(lines):
                    if any(
                        indicator in line for indicator in ["FAILED", "ERROR", "❌"]
                    ):
                        failure = {
                            "test_method": line.strip(),
                            "context": lines[max(0, i - 3) : i + 4],
                        }
                        failures.append(failure)

        return failures

    def run_single_test(self, test_key: str) -> TestResult:
        """Run a single test with detailed error capture"""
        config = self.test_configs[test_key]

        print(f"\n🚀 Running: {config['name']}")
        print(f"Command: {config['command']}")
        print("=" * 60)

        start_time = time.time()

        try:
            result = subprocess.run(
                config["command"],
                shell=True,
                capture_output=True,
                text=True,
                timeout=config.get("timeout", 60),
            )

            duration = time.time() - start_time

            # Parse output for specific failures
            specific_failures = self.parse_test_output(result.stdout, test_key)

            # Determine status
            if result.returncode == 0:
                status = "PASSED"
                print(f"✅ {config['name']} - PASSED ({result.returncode})")
            else:
                status = "FAILED"
                print(f"❌ {config['name']} - FAILED (exit code: {result.returncode})")

                # Print failure details immediately
                if specific_failures:
                    print("\n🔍 Specific Failures:")
                    for i, failure in enumerate(specific_failures, 1):
                        print(f"   {i}. {failure.get('test_method', 'Unknown test')}")
                        if "expected" in failure and "actual" in failure:
                            print(f"      Expected: {failure['expected']}")
                            print(f"      Actual: {failure['actual']}")
                        if "duration" in failure:
                            print(f"      Duration: {failure['duration']}")

                # Print error output if available
                if result.stderr.strip():
                    print("\n🚨 Error Output:")
                    print(
                        result.stderr[:500] + "..."
                        if len(result.stderr) > 500
                        else result.stderr
                    )

                if self.verbose:
                    print("\n📝 Full Output:")
                    print(
                        result.stdout[:1000] + "..."
                        if len(result.stdout) > 1000
                        else result.stdout
                    )

            return TestResult(
                name=config["name"],
                category=test_key,
                command=config["command"],
                status=status,
                exit_code=result.returncode,
                duration=duration,
                output=result.stdout,
                error_output=result.stderr,
                specific_failures=specific_failures,
            )

        except subprocess.TimeoutExpired:
            duration = time.time() - start_time
            print(f"⏰ {config['name']} - TIMEOUT after {duration:.1f}s")
            return TestResult(
                name=config["name"],
                category=test_key,
                command=config["command"],
                status="ERROR",
                exit_code=-1,
                duration=duration,
                error_output=f"Test timed out after {config.get('timeout', 60)}s",
            )

        except Exception as e:
            duration = time.time() - start_time
            print(f"💥 {config['name']} - ERROR: {str(e)}")
            return TestResult(
                name=config["name"],
                category=test_key,
                command=config["command"],
                status="ERROR",
                exit_code=-1,
                duration=duration,
                error_output=str(e),
            )

    def run_tests(self, test_keys: list[str]) -> TestSummary:
        """Run specified tests and return detailed summary"""
        print(f"\n🧪 Enhanced Test Runner - Running {len(test_keys)} test categories")
        print("=" * 80)

        for test_key in test_keys:
            if test_key not in self.test_configs:
                print(f"⚠️  Unknown test: {test_key}")
                continue

            result = self.run_single_test(test_key)
            self.results.append(result)

        # Generate summary
        total_duration = time.time() - self.start_time
        passed = sum(1 for r in self.results if r.is_success())
        failed = sum(1 for r in self.results if r.status == "FAILED")
        errors = sum(1 for r in self.results if r.status == "ERROR")

        summary = TestSummary(
            total_tests=len(self.results),
            passed=passed,
            failed=failed,
            errors=errors,
            skipped=0,
            total_duration=total_duration,
            results=self.results,
        )

        self.print_detailed_summary(summary)
        return summary

    def print_detailed_summary(self, summary: TestSummary):
        """Print comprehensive test summary with failure details"""
        print("\n" + "=" * 80)
        print("🧪 ENHANCED TEST SUMMARY")
        print("=" * 80)

        # Overall statistics
        print("📊 Results:")
        print(f"   Total Test Categories: {summary.total_tests}")
        print(f"   Passed: {summary.passed} ✅")
        print(f"   Failed: {summary.failed} ❌")
        print(f"   Errors: {summary.errors} 💥")
        print(f"   Success Rate: {summary.success_rate:.1f}%")
        print(f"   Total Duration: {summary.total_duration:.1f}s")

        # Category results
        print("\n📋 Category Results:")
        for result in summary.results:
            status_icon = (
                "✅"
                if result.is_success()
                else "❌" if result.status == "FAILED" else "💥"
            )
            print(f"   {status_icon} {result.name} ({result.duration:.1f}s)")

            # Show specific failures
            if result.specific_failures:
                for failure in result.specific_failures:
                    print(f"      └─ ❌ {failure.get('test_method', 'Unknown test')}")
                    if "expected" in failure and "actual" in failure:
                        print(f"         Expected: {failure['expected']}")
                        print(f"         Actual: {failure['actual']}")

        # Failed tests details
        failed_results = [r for r in summary.results if not r.is_success()]
        if failed_results:
            print("\n🔍 DETAILED FAILURE ANALYSIS")
            print("=" * 80)

            for i, result in enumerate(failed_results, 1):
                print(f"\n{i}. {result.name}")
                print(f"   Category: {result.category}")
                print(f"   Command: {result.command}")
                print(f"   Exit Code: {result.exit_code}")
                print(f"   Duration: {result.duration:.1f}s")

                if result.specific_failures:
                    print("   Specific Failures:")
                    for j, failure in enumerate(result.specific_failures, 1):
                        print(f"      {j}. {failure.get('test_method', 'Unknown')}")
                        if "file" in failure:
                            print(f"         File: {failure['file']}")
                        if "expected" in failure and "actual" in failure:
                            print(f"         Expected: {failure['expected']}")
                            print(f"         Actual: {failure['actual']}")

                if result.error_output.strip():
                    print("   Error Output:")
                    error_lines = result.error_output.strip().split("\n")[
                        :5
                    ]  # First 5 lines
                    for line in error_lines:
                        print(f"      {line}")
                    if len(result.error_output.strip().split("\n")) > 5:
                        print("      ... (truncated)")

        # Rerun instructions
        if failed_results:
            print("\n🔄 TO RERUN FAILED TESTS:")
            print("=" * 80)
            for result in failed_results:
                print(f"   python tests/run_tests.py --{result.category}")

            failed_categories = [r.category for r in failed_results]
            if len(failed_categories) > 1:
                print(
                    f"   python tests/run_tests.py {' '.join(f'--{cat}' for cat in failed_categories)}"
                )

        # Final status
        if summary.failed == 0 and summary.errors == 0:
            print("\n🎉 ALL TESTS PASSED!")
        else:
            print(f"\n⚠️  {summary.failed + summary.errors} TEST CATEGORIES FAILED")
            print("   Please review the detailed failure analysis above")


def main():
    parser = argparse.ArgumentParser(
        description="Enhanced Test Runner with Detailed Failure Reporting"
    )

    # Individual test options
    parser.add_argument(
        "--mock", action="store_true", help="Run mock integration tests"
    )
    parser.add_argument(
        "--salesforce", action="store_true", help="Run Salesforce integration tests"
    )
    parser.add_argument(
        "--core", action="store_true", help="Run knowledge base fundamentals tests"
    )
    parser.add_argument(
        "--search", action="store_true", help="Run search features tests"
    )

    # Real test options (CRITICAL!)
    parser.add_argument(
        "--real-end-to-end", action="store_true", help="Run real end-to-end tests"
    )
    parser.add_argument(
        "--real-llm", action="store_true", help="Run real LLM integration tests"
    )
    parser.add_argument(
        "--openai", action="store_true", help="Run real OpenAI integration tests"
    )
    parser.add_argument(
        "--production", action="store_true", help="Run production readiness tests"
    )

    # Server test options
    parser.add_argument("--api", action="store_true", help="Run API endpoint tests")
    parser.add_argument(
        "--kb", action="store_true", help="Run knowledge base search integration tests"
    )
    parser.add_argument(
        "--capability-override",
        action="store_true",
        help="Run capability override + retrieval flow tests",
    )
    parser.add_argument(
        "--cancellation-api", action="store_true", help="Run cancellation API tests"
    )
    parser.add_argument(
        "--cancellation-core",
        action="store_true",
        help="Run core cancellation module tests",
    )
    parser.add_argument(
        "--model-validation", action="store_true", help="Run model validation tests"
    )
    parser.add_argument(
        "--attachments-core",
        action="store_true",
        help="Run file attachments core tests",
    )
    parser.add_argument(
        "--attachments-api", action="store_true", help="Run file attachments API tests"
    )
    parser.add_argument(
        "--universal-attachments-api",
        action="store_true",
        help="Run universal attachments API tests",
    )

    # Meta options
    parser.add_argument("--all", action="store_true", help="Run all test categories")
    parser.add_argument("--mock-all", action="store_true", help="Run all mock tests")
    parser.add_argument(
        "--real",
        action="store_true",
        help="Run all real tests (REQUIRES: API key + server)",
    )
    parser.add_argument(
        "--server",
        action="store_true",
        help="Run all server tests (REQUIRES: running server)",
    )
    parser.add_argument("--verbose", "-v", action="store_true", help="Verbose output")

    # New options for enhanced functionality
    parser.add_argument(
        "--failed-only", action="store_true", help="Rerun only previously failed tests"
    )
    parser.add_argument(
        "--save-results", action="store_true", help="Save test results to JSON file"
    )

    args = parser.parse_args()

    # Determine which tests to run
    test_keys = []

    if args.all:
        test_keys = [
            "mock",
            "salesforce",
            "core",
            "search",
            "real-end-to-end",
            "real-llm",
            "openai",
            "production",
            "api",
            "kb",
            "cancellation-api",
            "cancellation-core",
            "model-validation",
        ]
    elif args.mock_all:
        test_keys = [
            "mock",
            "salesforce",
            "core",
            "search",
            "cancellation-core",
            "model-validation",
        ]
    elif args.real:
        test_keys = ["real-end-to-end", "real-llm", "openai", "production"]
    elif args.server:
        test_keys = ["api", "kb", "cancellation-api"]
    else:
        # Individual test flags
        if args.mock:
            test_keys.append("mock")
        if args.salesforce:
            test_keys.append("salesforce")
        if args.core:
            test_keys.append("core")
        if args.search:
            test_keys.append("search")
        if args.real_end_to_end:
            test_keys.append("real-end-to-end")
        if args.real_llm:
            test_keys.append("real-llm")
        if args.openai:
            test_keys.append("openai")
        if args.production:
            test_keys.append("production")
        if args.api:
            test_keys.append("api")
        if args.kb:
            test_keys.append("kb")
        if getattr(args, "capability_override", False):
            test_keys.append("capability-override")
        if getattr(args, "cancellation_api", False):
            test_keys.append("cancellation-api")
        if getattr(args, "cancellation_core", False):
            test_keys.append("cancellation-core")
        if getattr(args, "model_validation", False):
            test_keys.append("model-validation")
        if getattr(args, "attachments_core", False):
            test_keys.append("attachments-core")
        if getattr(args, "attachments_api", False):
            test_keys.append("attachments-api")
        if getattr(args, "universal_attachments_api", False):
            test_keys.append("universal-attachments-api")

    # Default to core tests if no specific tests specified
    if not test_keys:
        test_keys = ["core"]

    # Run tests
    runner = EnhancedTestRunner(verbose=args.verbose)
    summary = runner.run_tests(test_keys)

    # Save results if requested
    if args.save_results:
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        filename = f"test_results_{timestamp}.json"

        results_data = {
            "timestamp": datetime.now().isoformat(),
            "summary": {
                "total_tests": summary.total_tests,
                "passed": summary.passed,
                "failed": summary.failed,
                "errors": summary.errors,
                "success_rate": summary.success_rate,
                "total_duration": summary.total_duration,
            },
            "results": [
                {
                    "name": r.name,
                    "category": r.category,
                    "status": r.status,
                    "exit_code": r.exit_code,
                    "duration": r.duration,
                    "specific_failures": r.specific_failures,
                }
                for r in summary.results
            ],
        }

        with open(filename, "w") as f:
            json.dump(results_data, f, indent=2)

        print(f"\n💾 Test results saved to: {filename}")

    # Exit with appropriate code
    sys.exit(0 if summary.failed == 0 and summary.errors == 0 else 1)


if __name__ == "__main__":
    main()
