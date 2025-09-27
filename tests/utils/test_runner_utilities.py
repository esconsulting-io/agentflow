#!/usr/bin/env python3
"""
Test Runner Utilities

Consolidated utilities for test runners to eliminate duplicate code and provide
consistent functionality across all test execution scripts.

This module provides:
- Progress tracking with visual indicators
- Test execution with timeout handling
- Result formatting and reporting
- Common data structures for test results
"""

import subprocess
import threading
import time
from dataclasses import dataclass, field
from enum import Enum


class TestStatus(Enum):
    """Test execution status."""

    PENDING = "pending"
    RUNNING = "running"
    PASSED = "passed"
    FAILED = "failed"
    ERROR = "error"
    TIMEOUT = "timeout"
    SKIPPED = "skipped"


@dataclass
class TestResult:
    """Standardized test result structure."""

    name: str
    file_path: str
    command: str
    status: TestStatus
    duration: float
    exit_code: int = 0
    stdout: str = ""
    stderr: str = ""
    error_details: str | None = None
    start_time: float = 0.0

    @property
    def is_success(self) -> bool:
        return self.status == TestStatus.PASSED and self.exit_code == 0


@dataclass
class TestSuite:
    """Collection of test results with summary statistics."""

    name: str
    results: list[TestResult] = field(default_factory=list)
    start_time: float = 0.0
    end_time: float = 0.0

    @property
    def duration(self) -> float:
        return self.end_time - self.start_time if self.end_time > 0 else 0

    @property
    def total_tests(self) -> int:
        return len(self.results)

    @property
    def passed(self) -> int:
        return sum(1 for r in self.results if r.is_success)

    @property
    def failed(self) -> int:
        return sum(1 for r in self.results if r.status == TestStatus.FAILED)

    @property
    def errors(self) -> int:
        return sum(1 for r in self.results if r.status == TestStatus.ERROR)

    @property
    def timeouts(self) -> int:
        return sum(1 for r in self.results if r.status == TestStatus.TIMEOUT)

    @property
    def success_rate(self) -> float:
        return (self.passed / max(1, self.total_tests)) * 100


class ProgressTracker:
    """Unified progress tracking with visual indicators and background updates."""

    def __init__(
        self,
        total_tests: int,
        suite_name: str = "tests",
        update_interval: float = 2.0,
        show_progress_bar: bool = True,
    ):
        self.total_tests = total_tests
        self.suite_name = suite_name
        self.update_interval = update_interval
        self.show_progress_bar = show_progress_bar

        # State tracking
        self.completed_tests = 0
        self.failed_tests = 0
        self.current_test = None
        self.current_test_start = None
        self.suite_start_time = time.time()
        self.last_update = 0

        # Threading
        self.stop_event = threading.Event()
        self.updater_thread = None

        if self.show_progress_bar:
            self._start_background_updater()

    def _start_background_updater(self):
        """Start background thread for progress updates."""
        self.updater_thread = threading.Thread(
            target=self._background_updater, daemon=True
        )
        self.updater_thread.start()

    def _background_updater(self):
        """Background thread that updates progress periodically."""
        while not self.stop_event.is_set():
            current_time = time.time()
            if current_time - self.last_update >= self.update_interval:
                self._show_progress_update()
                self.last_update = current_time
            time.sleep(0.5)

    def _show_progress_update(self):
        """Display current progress with progress bar."""
        if not self.current_test:
            return

        elapsed = time.time() - self.suite_start_time
        progress = self.completed_tests / self.total_tests

        # Estimate remaining time
        if self.completed_tests > 0:
            avg_time = elapsed / self.completed_tests
            eta = (self.total_tests - self.completed_tests) * avg_time
            eta_str = f"{eta:.0f}s" if eta < 60 else f"{eta/60:.1f}m"
        else:
            eta_str = "unknown"

        # Progress bar
        bar_width = 25
        filled = int(bar_width * progress)
        bar = "█" * filled + "░" * (bar_width - filled)

        # Current test duration
        current_duration = (
            time.time() - self.current_test_start if self.current_test_start else 0
        )

        print(
            f"\r[{bar}] {progress*100:.1f}% | {self.completed_tests}/{self.total_tests} | "
            f"ETA: {eta_str} | Current: {current_duration:.0f}s",
            end="",
            flush=True,
        )

    def start_test(self, test_name: str):
        """Mark start of test execution."""
        self.current_test = test_name
        self.current_test_start = time.time()
        self._print_status(f"🔍 Starting: {test_name}")

    def complete_test(self, test_name: str, success: bool, duration: float):
        """Mark test completion."""
        self.completed_tests += 1
        if not success:
            self.failed_tests += 1

        icon = "✅" if success else "❌"
        self._print_status(f"{icon} Completed: {test_name} ({duration:.1f}s)")
        self.current_test = None
        self.current_test_start = None

    def _print_status(self, message: str):
        """Print status message (clears progress bar first)."""
        if self.show_progress_bar:
            print(f"\r{' ' * 100}\r{message}")
        else:
            print(message)

    def finalize(self):
        """Stop progress tracking and cleanup."""
        self.stop_event.set()
        if self.updater_thread:
            self.updater_thread.join(timeout=1.0)

        elapsed = time.time() - self.suite_start_time
        if self.show_progress_bar:
            print(f"\r{' ' * 100}\r", end="")  # Clear progress line
        print(f"⏱️  Total time: {elapsed:.1f}s")


class DotProgressIndicator:
    """Simple dot-based progress indicator for long-running tests."""

    def __init__(self, interval: float = 2.0):
        self.interval = interval
        self.stop_event = threading.Event()
        self.dot_thread = None

    def start(self, message: str = "Progress: "):
        """Start showing dots."""
        print(message, end="", flush=True)

        def print_dots():
            while not self.stop_event.is_set():
                print(".", end="", flush=True)
                if self.stop_event.wait(self.interval):
                    break

        self.dot_thread = threading.Thread(target=print_dots, daemon=True)
        self.dot_thread.start()

    def stop(self):
        """Stop showing dots."""
        if self.dot_thread:
            self.stop_event.set()
            self.dot_thread.join(timeout=0.5)
            print()  # New line after dots


class TestExecutor:
    """Unified test execution with consistent timeout and error handling."""

    def __init__(self, default_timeout: int = 60, verbose: bool = False):
        self.default_timeout = default_timeout
        self.verbose = verbose

    def run_test_file(
        self,
        command: str,
        test_name: str,
        timeout: int | None = None,
        show_dots: bool = False,
        dot_interval: float = 2.0,
    ) -> TestResult:
        """
        Execute a single test file with comprehensive error handling.

        Args:
            command: Shell command to execute
            test_name: Display name for the test
            timeout: Override default timeout
            show_dots: Show progress dots for long tests
            dot_interval: Interval between dots
        """
        if self.verbose:
            print(f"\n🧪 Running: {test_name}")
            print(f"   Command: {command}")
            print("   " + "=" * 60)

        start_time = time.time()
        timeout = timeout or self.default_timeout

        # Setup progress indication
        dot_indicator = None
        if show_dots:
            dot_indicator = DotProgressIndicator(dot_interval)
            dot_indicator.start("   Progress: ")

        try:
            result = subprocess.run(
                command, shell=True, capture_output=True, text=True, timeout=timeout
            )

            duration = time.time() - start_time

            if result.returncode == 0:
                status = TestStatus.PASSED
                if self.verbose:
                    print(f"   ✅ PASSED ({duration:.1f}s)")
            else:
                status = TestStatus.FAILED
                if self.verbose:
                    print(f"   ❌ FAILED ({duration:.1f}s)")
                    if result.stderr.strip():
                        print(f"   Error: {result.stderr[:200]}...")

            return TestResult(
                name=test_name,
                file_path=command.split()[-1] if " " in command else command,
                command=command,
                status=status,
                duration=duration,
                exit_code=result.returncode,
                stdout=result.stdout,
                stderr=result.stderr,
                start_time=start_time,
            )

        except subprocess.TimeoutExpired:
            duration = time.time() - start_time
            if self.verbose:
                print(f"   ⏰ TIMEOUT ({duration:.1f}s)")

            return TestResult(
                name=test_name,
                file_path=command.split()[-1] if " " in command else command,
                command=command,
                status=TestStatus.TIMEOUT,
                duration=duration,
                exit_code=-1,
                error_details=f"Test timed out after {timeout}s",
                start_time=start_time,
            )

        except Exception as e:
            duration = time.time() - start_time
            if self.verbose:
                print(f"   💥 ERROR ({duration:.1f}s): {str(e)}")

            return TestResult(
                name=test_name,
                file_path=command.split()[-1] if " " in command else command,
                command=command,
                status=TestStatus.ERROR,
                duration=duration,
                exit_code=-1,
                error_details=str(e),
                start_time=start_time,
            )

        finally:
            if dot_indicator:
                dot_indicator.stop()


class TestSummaryFormatter:
    """Unified test result formatting and reporting."""

    @staticmethod
    def print_detailed_summary(
        suite: TestSuite,
        show_failures: bool = True,
        show_performance: bool = True,
        max_failures: int = 10,
    ):
        """Print comprehensive test execution summary."""
        print("\n" + "=" * 80)
        print("📊 TEST EXECUTION SUMMARY")
        print("=" * 80)

        # Overall statistics
        print("🎯 Overall Results:")
        print(f"   Total Tests: {suite.total_tests}")
        print(f"   Passed: {suite.passed} ✅")
        print(f"   Failed: {suite.failed} ❌")
        print(f"   Errors: {suite.errors} 💥")
        print(f"   Timeouts: {suite.timeouts} ⏰")
        print(f"   Success Rate: {suite.success_rate:.1f}%")
        print(f"   Total Duration: {suite.duration:.1f}s")

        # Performance summary
        if show_performance and suite.results:
            print("\n⏱️  Performance Summary:")
            sorted_results = sorted(
                suite.results, key=lambda x: x.duration, reverse=True
            )
            print("   Slowest Tests:")
            for result in sorted_results[:5]:
                icon = "✅" if result.is_success else "❌"
                print(f"      {icon} {result.name:35} {result.duration:6.1f}s")

        # Failed tests detail
        if show_failures:
            failed_results = [r for r in suite.results if not r.is_success]
            if failed_results:
                print(f"\n❌ FAILED TESTS DETAIL ({len(failed_results)} failures):")
                for i, result in enumerate(failed_results[:max_failures], 1):
                    print(f"\n   {i}. {result.name}")
                    print(f"      Status: {result.status.value}")
                    print(f"      Duration: {result.duration:.1f}s")
                    print(f"      Command: {result.command}")

                    if result.error_details:
                        print(f"      Error: {result.error_details}")

                    if result.stderr.strip():
                        error_lines = result.stderr.strip().split("\n")[:3]
                        print("      Stderr:")
                        for line in error_lines:
                            if line.strip():
                                print(f"         {line[:100]}")

                if len(failed_results) > max_failures:
                    print(
                        f"\n   ... and {len(failed_results) - max_failures} more failures"
                    )

        # Final status
        if suite.failed == 0 and suite.errors == 0 and suite.timeouts == 0:
            print("\n🎉 ALL TESTS PASSED!")
        else:
            failures = suite.failed + suite.errors + suite.timeouts
            print(f"\n⚠️  {failures} TEST(S) FAILED")
            print("   Please review the detailed failure analysis above")

    @staticmethod
    def print_compact_summary(suite: TestSuite):
        """Print compact one-line summary."""
        total = suite.total_tests
        passed = suite.passed
        failed = suite.failed + suite.errors + suite.timeouts

        status = "✅ PASSED" if failed == 0 else "❌ FAILED"
        print(
            f"{status} - {passed}/{total} tests passed ({suite.success_rate:.1f}%) "
            f"in {suite.duration:.1f}s"
        )

    @staticmethod
    def get_rerun_commands(
        suite: TestSuite, runner_script: str = "pytest"
    ) -> list[str]:
        """Generate rerun commands for failed tests."""
        failed_results = [r for r in suite.results if not r.is_success]
        if not failed_results:
            return []

        commands = []
        for result in failed_results:
            if result.file_path:
                commands.append(f"{runner_script} {result.file_path}")

        return commands


def remove_duplicates_from_list(
    items: list[tuple[str, str, str]], key_index: int = 0
) -> list[tuple[str, str, str]]:
    """
    Remove duplicate entries from test file lists.

    Args:
        items: List of tuples (file, name, category)
        key_index: Index of tuple element to use as uniqueness key

    Returns:
        List with duplicates removed, preserving order
    """
    seen = set()
    result = []

    for item in items:
        key = item[key_index]
        if key not in seen:
            seen.add(key)
            result.append(item)

    return result


def create_pytest_command(
    test_path: str,
    verbose: bool = True,
    markers: str | None = None,
    additional_args: list[str] | None = None,
) -> str:
    """Create standardized pytest command."""
    cmd_parts = ["python", "-m", "pytest", test_path]

    if verbose:
        cmd_parts.append("-v")

    cmd_parts.extend(["--tb=short", "--no-header", "--disable-warnings"])

    if markers:
        cmd_parts.extend(["-m", markers])

    if additional_args:
        cmd_parts.extend(additional_args)

    return " ".join(cmd_parts)


# Convenience functions for common patterns
def run_tests_with_progress(
    test_files: list[tuple[str, str, str]],
    executor: TestExecutor,
    suite_name: str = "Test Suite",
) -> TestSuite:
    """Run a list of tests with unified progress tracking."""
    suite = TestSuite(name=suite_name, start_time=time.time())
    tracker = ProgressTracker(len(test_files), suite_name)

    try:
        for test_file, test_name, speed in test_files:
            tracker.start_test(test_name)

            # Create command
            if test_file.endswith(".py"):
                command = create_pytest_command(f"tests/core/{test_file}")
            else:
                command = f"python {test_file}"

            # Determine if we should show dots
            show_dots = speed in ["slow", "very_slow"]
            timeout = 120 if speed == "slow" else 300 if speed == "very_slow" else 60

            result = executor.run_test_file(command, test_name, timeout, show_dots)
            suite.results.append(result)

            tracker.complete_test(test_name, result.is_success, result.duration)

    finally:
        tracker.finalize()
        suite.end_time = time.time()

    return suite
