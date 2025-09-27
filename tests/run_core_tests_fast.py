#!/usr/bin/env python3
"""
Fast Core Test Runner with Progress Feedback

Optimized version of core tests with:
- Real-time progress updates
- Individual test file execution for better feedback
- Performance optimizations
- Parallel execution where safe
"""

import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

# Import consolidated utilities
from tests.utils.test_runner_utilities import (
    TestExecutor,
    TestSuite,
    TestSummaryFormatter,
    remove_duplicates_from_list,
)


class FastCoreTestRunner:
    def __init__(self):
        # Use consolidated utilities for deduplication and test execution
        test_files_raw = [
            ("test_json_serialization.py", "JSON Serialization", "fast"),
            ("test_async_tool_stream.py", "Async Tool Stream", "fast"),
            ("test_nested_tool_events.py", "Nested Tool Events", "medium"),
            ("test_model_validation.py", "Model Validation", "medium"),
            ("test_file_attachments.py", "File Attachments", "medium"),
            ("test_cancellation_core.py", "Cancellation Core", "slow"),
            ("test_vision_functionality.py", "Vision Functionality", "slow"),
            (
                "knowledge_base_fundamentals_test.py",
                "Knowledge Base Fundamentals",
                "slow",
            ),
            ("test_search_features.py", "Search Features", "slow"),
            ("test_multi_kb_retrieval.py", "Multi-KB Retrieval", "slow"),
        ]

        # Remove any duplicates using consolidated utility
        self.test_files = remove_duplicates_from_list(test_files_raw, key_index=0)

        # Use consolidated test executor
        self.executor = TestExecutor(default_timeout=60, verbose=True)
        self.results = []
        self.start_time = time.time()

    def run_test_file(
        self, test_file: str, test_name: str, speed: str
    ) -> tuple[str, bool, float, str]:
        """Run a single test file using consolidated utilities"""
        # Create command
        cmd = f"python -m pytest tests/core/{test_file} -v --tb=short --no-header --disable-warnings"

        # Determine timeout and progress indication
        timeout = 120 if speed == "slow" else 60
        show_dots = speed == "slow"

        # Use consolidated test executor
        result = self.executor.run_test_file(cmd, test_name, timeout, show_dots)

        # Return in legacy format for compatibility
        return (
            result.name,
            result.is_success,
            result.duration,
            result.stdout + ("\nSTDERR:\n" + result.stderr if result.stderr else ""),
        )

    def run_tests_sequential(self) -> bool:
        """Run tests sequentially with progress updates"""
        print("🚀 Fast Core Test Runner - Sequential Mode")
        print("=" * 60)

        total_tests = len(self.test_files)
        passed = 0
        failed = 0

        for i, (test_file, test_name, speed) in enumerate(self.test_files, 1):
            print(f"\n📊 Progress: {i}/{total_tests} ({(i-1)/total_tests*100:.0f}%)")

            test_name_result, success, duration, output = self.run_test_file(
                test_file, test_name, speed
            )

            if success:
                passed += 1
            else:
                failed += 1

            self.results.append(
                {
                    "name": test_name_result,
                    "file": test_file,
                    "success": success,
                    "duration": duration,
                    "output": output,
                }
            )

        total_duration = time.time() - self.start_time

        # Create test suite for consolidated reporting
        suite = TestSuite(name="Core Tests Sequential")
        for result in self.results:
            from tests.utils.test_runner_utilities import TestResult, TestStatus

            test_result = TestResult(
                name=result["name"],
                file_path=result["file"],
                command=f"pytest tests/core/{result['file']}",
                status=TestStatus.PASSED if result["success"] else TestStatus.FAILED,
                duration=result["duration"],
                stdout=result["output"],
            )
            suite.results.append(test_result)

        # Use consolidated summary formatter
        TestSummaryFormatter.print_detailed_summary(
            suite, show_failures=True, show_performance=True
        )

        return failed == 0

    def run_tests_parallel_safe(self) -> bool:
        """Run safe tests in parallel, others sequentially"""
        print("🚀 Fast Core Test Runner - Hybrid Mode")
        print("=" * 60)

        # Separate safe parallel tests from sequential tests
        parallel_tests = [
            (f, n, s) for f, n, s in self.test_files if s in ["fast", "medium"]
        ]
        sequential_tests = [(f, n, s) for f, n, s in self.test_files if s == "slow"]

        total_tests = len(self.test_files)
        passed = 0
        failed = 0

        # Run safe tests in parallel
        if parallel_tests:
            print(
                f"\n🏃‍♂️ Running {len(parallel_tests)} fast/medium tests in parallel..."
            )

            with ThreadPoolExecutor(max_workers=3) as executor:
                future_to_test = {
                    executor.submit(self.run_test_file, test_file, test_name, speed): (
                        test_file,
                        test_name,
                        speed,
                    )
                    for test_file, test_name, speed in parallel_tests
                }

                for future in as_completed(future_to_test):
                    test_file, test_name, speed = future_to_test[future]
                    try:
                        test_name_result, success, duration, output = future.result()
                        if success:
                            passed += 1
                        else:
                            failed += 1

                        self.results.append(
                            {
                                "name": test_name_result,
                                "file": test_file,
                                "success": success,
                                "duration": duration,
                                "output": output,
                            }
                        )
                    except Exception as e:
                        print(f"❌ Exception in {test_name}: {e}")
                        failed += 1

        # Run slow tests sequentially
        if sequential_tests:
            print(f"\n🐌 Running {len(sequential_tests)} slow tests sequentially...")

            for i, (test_file, test_name, speed) in enumerate(sequential_tests, 1):
                print(f"\n📊 Slow Test Progress: {i}/{len(sequential_tests)}")

                test_name_result, success, duration, output = self.run_test_file(
                    test_file, test_name, speed
                )

                if success:
                    passed += 1
                else:
                    failed += 1

                self.results.append(
                    {
                        "name": test_name_result,
                        "file": test_file,
                        "success": success,
                        "duration": duration,
                        "output": output,
                    }
                )

        total_duration = time.time() - self.start_time

        # Create test suite for consolidated reporting
        suite = TestSuite(name="Core Tests Hybrid")
        for result in self.results:
            from tests.utils.test_runner_utilities import TestResult, TestStatus

            test_result = TestResult(
                name=result["name"],
                file_path=result["file"],
                command=f"pytest tests/core/{result['file']}",
                status=TestStatus.PASSED if result["success"] else TestStatus.FAILED,
                duration=result["duration"],
                stdout=result["output"],
            )
            suite.results.append(test_result)

        # Use consolidated summary formatter
        TestSummaryFormatter.print_detailed_summary(
            suite, show_failures=True, show_performance=True
        )

        return failed == 0


def main():
    runner = FastCoreTestRunner()

    # Check if we're in the right directory
    if not Path("tests/core").exists():
        print("❌ Error: tests/core directory not found")
        print("   Please run from the agentflow root directory")
        sys.exit(1)

    # Run tests
    print("Choose mode:")
    print("1. Sequential (safer, slower)")
    print("2. Hybrid (parallel safe tests, sequential slow tests)")

    choice = input("Enter choice (1 or 2, default=2): ").strip() or "2"

    if choice == "1":
        success = runner.run_tests_sequential()
    else:
        success = runner.run_tests_parallel_safe()

    sys.exit(0 if success else 1)


if __name__ == "__main__":
    main()
