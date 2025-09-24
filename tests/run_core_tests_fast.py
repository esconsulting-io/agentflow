#!/usr/bin/env python3
"""
Fast Core Test Runner with Progress Feedback

Optimized version of core tests with:
- Real-time progress updates
- Individual test file execution for better feedback
- Performance optimizations
- Parallel execution where safe
"""

import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path


class FastCoreTestRunner:
    def __init__(self):
        self.test_files = [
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
            ("test_multi_kb_retrieval.py", "Multi-KB Retrieval", "slow"),
        ]

        self.results = []
        self.start_time = time.time()

    def run_test_file(
        self, test_file: str, test_name: str, speed: str
    ) -> tuple[str, bool, float, str]:
        """Run a single test file with timing"""
        print(f"\n🧪 Running: {test_name}")
        print(f"   File: {test_file}")
        print(f"   Speed: {speed}")
        print("   " + "=" * 50)

        start_time = time.time()

        try:
            # Use pytest with real-time output
            cmd = [
                "python3",
                "-m",
                "pytest",
                f"tests/core/{test_file}",
                "-v",
                "--tb=short",
                "--no-header",
                "--disable-warnings",
            ]

            # Add progress dots for slow tests
            if speed == "slow":
                print("   Progress: ", end="", flush=True)

                def print_dots():
                    while not hasattr(print_dots, "stop"):
                        print(".", end="", flush=True)
                        time.sleep(2)

                dot_thread = threading.Thread(target=print_dots)
                dot_thread.daemon = True
                dot_thread.start()

                try:
                    result = subprocess.run(
                        cmd, capture_output=True, text=True, timeout=120
                    )
                finally:
                    print_dots.stop = True
                    dot_thread.join(timeout=0.1)
                    print()  # New line after dots
            else:
                result = subprocess.run(cmd, capture_output=True, text=True, timeout=60)

            duration = time.time() - start_time

            if result.returncode == 0:
                print(f"   ✅ PASSED ({duration:.1f}s)")
                return test_name, True, duration, result.stdout
            else:
                print(f"   ❌ FAILED ({duration:.1f}s)")
                if result.stderr:
                    print(f"   Error: {result.stderr[:200]}...")
                return (
                    test_name,
                    False,
                    duration,
                    result.stdout + "\nSTDERR:\n" + result.stderr,
                )

        except subprocess.TimeoutExpired:
            duration = time.time() - start_time
            print(f"   ⏰ TIMEOUT ({duration:.1f}s)")
            return test_name, False, duration, "Test timed out"
        except Exception as e:
            duration = time.time() - start_time
            print(f"   💥 ERROR ({duration:.1f}s): {str(e)}")
            return test_name, False, duration, str(e)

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

        print("\n" + "=" * 60)
        print("📊 FINAL RESULTS")
        print("=" * 60)
        print(f"Total Tests: {total_tests}")
        print(f"Passed: {passed} ✅")
        print(f"Failed: {failed} ❌")
        print(f"Success Rate: {passed/total_tests*100:.1f}%")
        print(f"Total Duration: {total_duration:.1f}s")

        if failed > 0:
            print("\n❌ FAILED TESTS:")
            for result in self.results:
                if not result["success"]:
                    print(f"   • {result['name']} ({result['duration']:.1f}s)")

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

        print("\n" + "=" * 60)
        print("📊 FINAL RESULTS")
        print("=" * 60)
        print(f"Total Tests: {total_tests}")
        print(f"Passed: {passed} ✅")
        print(f"Failed: {failed} ❌")
        print(f"Success Rate: {passed/total_tests*100:.1f}%")
        print(f"Total Duration: {total_duration:.1f}s")

        # Show timing breakdown
        print("\n⏱️  TIMING BREAKDOWN:")
        self.results.sort(key=lambda x: x["duration"], reverse=True)
        for result in self.results:
            status = "✅" if result["success"] else "❌"
            print(f"   {status} {result['name']:30} {result['duration']:6.1f}s")

        if failed > 0:
            print("\n❌ FAILED TESTS:")
            for result in self.results:
                if not result["success"]:
                    print(f"   • {result['name']} ({result['duration']:.1f}s)")
                    # Show first few lines of error
                    error_lines = result["output"].split("\n")[:3]
                    for line in error_lines:
                        if line.strip():
                            print(f"     {line[:80]}...")
                            break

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
