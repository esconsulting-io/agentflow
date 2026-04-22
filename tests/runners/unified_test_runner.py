#!/usr/bin/env python3
"""
AgentFlow Unified Test Runner

A consolidated test runner that combines functionality from all existing test runners
with improved organization, parallel execution, detailed reporting, and flexible profiles.

Features:
- Multiple test profiles (quick, comprehensive, ci, etc.)
- Parallel and sequential execution strategies
- Detailed failure reporting with reruns
- Progress tracking with visual indicators
- Performance benchmarking and baseline comparison
- JSON output for CI/CD integration
- Automatic test discovery and categorization

Usage Examples:
    uv run python tests/runners/unified_test_runner.py                    # Run default profile
    uv run python tests/runners/unified_test_runner.py --profile quick    # Fast tests only
    uv run python tests/runners/unified_test_runner.py --profile ci       # CI-suitable tests
    uv run python tests/runners/unified_test_runner.py --profile full     # All tests
    uv run python tests/runners/unified_test_runner.py --unit --core      # Specific categories
    uv run python tests/runners/unified_test_runner.py --parallel 4       # Custom parallel workers
    uv run python tests/runners/unified_test_runner.py --failed-only      # Rerun failed tests
    uv run python tests/runners/unified_test_runner.py --save-baseline    # Save performance baseline
"""

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import threading
import time
from typing import Any

import yaml

# Prevent botocore from probing EC2 instance metadata during local/CI test runs.
os.environ.setdefault("AWS_EC2_METADATA_DISABLED", "true")


class TestCategory(Enum):
    """Test categories for organization and filtering."""

    UNIT = "unit"
    CORE = "core"
    INTEGRATION = "integration"
    API = "api"
    KNOWLEDGE = "knowledge"
    EVALUATION = "evaluation"
    REAL = "real"
    E2E = "e2e"


class TestSpeed(Enum):
    """Test execution speed categories."""

    FAST = "fast"  # < 10 seconds
    MEDIUM = "medium"  # 10-60 seconds
    SLOW = "slow"  # 60-300 seconds
    VERY_SLOW = "very_slow"  # > 300 seconds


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
class TestFile:
    """Represents a single test file or test suite."""

    path: str
    name: str
    category: TestCategory
    speed: TestSpeed
    command: str
    timeout: int = 60
    requires_server: bool = False
    requires_api_key: bool = False
    parallel_safe: bool = True
    critical: bool = True
    description: str = ""
    dependencies: set[str] = field(default_factory=set)
    markers: set[str] = field(default_factory=set)


@dataclass
class TestResult:
    """Detailed test execution result."""

    test_file: TestFile
    status: TestStatus
    duration: float
    start_time: float
    exit_code: int = 0
    stdout: str = ""
    stderr: str = ""
    specific_failures: list[dict[str, Any]] = field(default_factory=list)
    performance_metrics: dict[str, float] = field(default_factory=dict)
    error_details: str | None = None

    @property
    def is_success(self) -> bool:
        return self.status == TestStatus.PASSED and self.exit_code == 0


@dataclass
class TestSuite:
    """Collection of test results with summary statistics."""

    name: str
    tests: list[TestFile]
    results: list[TestResult] = field(default_factory=list)
    start_time: float = 0
    end_time: float = 0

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
    """Real-time progress tracking with visual indicators."""

    def __init__(self, total_tests: int, suite_name: str):
        self.total_tests = total_tests
        self.suite_name = suite_name
        self.completed = 0
        self.current_test = None
        self.start_time = time.time()
        self.last_update = 0
        self.update_interval = 2.0
        self.stop_event = threading.Event()

        # Start background updater
        self.updater = threading.Thread(target=self._background_update, daemon=True)
        self.updater.start()

    def start_test(self, test_name: str):
        """Mark start of test execution."""
        self.current_test = test_name
        self._print_status(f"🔍 Running: {test_name}")

    def complete_test(self, test_name: str, success: bool, duration: float):
        """Mark test completion."""
        self.completed += 1
        icon = "✅" if success else "❌"
        self._print_status(f"{icon} Completed: {test_name} ({duration:.1f}s)")
        self.current_test = None

    def _background_update(self):
        """Background thread for progress updates."""
        while not self.stop_event.is_set():
            if time.time() - self.last_update >= self.update_interval:
                self._show_progress()
                self.last_update = time.time()
            time.sleep(0.5)

    def _show_progress(self):
        """Display current progress."""
        if self.current_test:
            elapsed = time.time() - self.start_time
            progress = self.completed / self.total_tests

            # Estimate remaining time
            if self.completed > 0:
                avg_time = elapsed / self.completed
                eta = (self.total_tests - self.completed) * avg_time
                eta_str = f"{eta:.0f}s" if eta < 60 else f"{eta / 60:.1f}m"
            else:
                eta_str = "unknown"

            # Progress bar
            bar_width = 25
            filled = int(bar_width * progress)
            bar = "█" * filled + "░" * (bar_width - filled)

            print(
                f"\r[{bar}] {progress * 100:.1f}% | {self.completed}/{self.total_tests} | ETA: {eta_str}",
                end="",
                flush=True,
            )

    def _print_status(self, message: str):
        """Print status message (clears progress bar)."""
        print(f"\r{' ' * 80}\r{message}")

    def finalize(self):
        """Stop progress tracking."""
        self.stop_event.set()
        self.updater.join(timeout=1.0)
        elapsed = time.time() - self.start_time
        print(f"\n⏱️  Total time: {elapsed:.1f}s")


class UnifiedTestRunner:
    """Consolidated test runner with all features from existing runners."""

    def __init__(self, config_path: str | None = None):
        # Use external config file by default
        if config_path is None:
            config_path = "tests/config/test_runner_config.yaml"
        self.config = self._load_config(config_path)
        self.test_files = self._discover_tests()
        self.baseline_file = Path("tests/performance_baseline.json")
        self.results_dir = Path("tests/results")
        self.results_dir.mkdir(exist_ok=True)

    def _load_config(self, config_path: str | None) -> dict[str, Any]:
        """Load test runner configuration."""
        default_config = {
            "profiles": {
                "quick": {
                    "categories": ["unit"],
                    "speeds": ["fast"],
                    "parallel_workers": 4,
                    "timeout_multiplier": 1.0,
                    "description": "Fast unit tests only",
                },
                "core": {
                    "categories": ["unit", "core"],
                    "speeds": ["fast", "medium"],
                    "parallel_workers": 3,
                    "timeout_multiplier": 1.0,
                    "description": "Core functionality tests",
                },
                "integration": {
                    "categories": ["unit", "core", "integration"],
                    "speeds": ["fast", "medium", "slow"],
                    "parallel_workers": 2,
                    "timeout_multiplier": 1.5,
                    "description": "Integration tests with mocks",
                },
                "ci": {
                    "categories": ["unit", "core", "integration", "api"],
                    "speeds": ["fast", "medium", "slow"],
                    "exclude_markers": ["real_api", "flaky"],
                    "parallel_workers": 2,
                    "timeout_multiplier": 2.0,
                    "description": "CI-safe tests without external dependencies",
                },
                "full": {
                    "categories": [
                        "unit",
                        "core",
                        "integration",
                        "api",
                        "knowledge",
                        "evaluation",
                    ],
                    "speeds": ["fast", "medium", "slow"],
                    "parallel_workers": 2,
                    "timeout_multiplier": 2.0,
                    "description": "Comprehensive test suite",
                },
                "real": {
                    "categories": ["real", "e2e"],
                    "speeds": ["slow", "very_slow"],
                    "requires_api_key": True,
                    "parallel_workers": 1,
                    "timeout_multiplier": 3.0,
                    "description": "Tests requiring real API keys and services",
                },
            },
            "performance_thresholds": {
                "unit": 10.0,
                "core": 30.0,
                "integration": 120.0,
                "api": 60.0,
                "knowledge": 180.0,
                "evaluation": 300.0,
                "real": 600.0,
                "e2e": 900.0,
            },
            "default_profile": "core",
            "max_parallel_workers": 4,
            "output_format": "detailed",
        }

        if config_path and Path(config_path).exists():
            try:
                with open(config_path) as f:
                    user_config = yaml.safe_load(f)
                # Merge configs (user overrides default)
                for key, value in user_config.items():
                    if key in default_config and isinstance(value, dict):
                        default_config[key].update(value)
                    else:
                        default_config[key] = value
            except OSError as e:
                print(f"⚠️  Warning: Failed to load config {config_path}: {e}")

        return default_config

    def _discover_tests(self) -> list[TestFile]:
        """Discover all available test files and categorize them."""
        test_files = []
        tests_root = Path("tests")

        # Define test file mappings with metadata
        test_definitions = [
            # Unit Tests - Fast, isolated
            TestFile(
                "tests/unit/framework/test_agent_core.py",
                "Agent Core",
                TestCategory.UNIT,
                TestSpeed.FAST,
                "uv run python -m pytest tests/unit/framework/test_agent_core.py -v",
                60,
                description="Core agent functionality and tool management",
            ),
            TestFile(
                "tests/unit/framework/test_tool_registration.py",
                "Tool Registration",
                TestCategory.UNIT,
                TestSpeed.FAST,
                "uv run python -m pytest tests/unit/framework/test_tool_registration.py -v",
                45,
                description="Tool decorator and registry system",
            ),
            TestFile(
                "tests/unit/framework/test_endpoint_coverage.py",
                "Endpoint Coverage",
                TestCategory.UNIT,
                TestSpeed.FAST,
                "uv run python -m pytest tests/unit/framework/test_endpoint_coverage.py -v",
                30,
                description="API endpoint model validation",
            ),
            # Core Framework Tests
            TestFile(
                "tests/component/streaming/test_json_serialization.py",
                "JSON Serialization",
                TestCategory.CORE,
                TestSpeed.FAST,
                "uv run python -m pytest tests/component/streaming/test_json_serialization.py -v",
                40,
                description="Event and model serialization",
            ),
            TestFile(
                "tests/component/tools/test_async_tool_stream.py",
                "Async Tool Stream",
                TestCategory.CORE,
                TestSpeed.FAST,
                "uv run python -m pytest tests/component/tools/test_async_tool_stream.py -v",
                30,
                description="Async tool execution and streaming",
            ),
            TestFile(
                "tests/component/tools/test_nested_tool_events.py",
                "Nested Tool Events",
                TestCategory.CORE,
                TestSpeed.MEDIUM,
                "uv run python -m pytest tests/component/tools/test_nested_tool_events.py -v",
                45,
                description="Complex nested tool execution flows",
            ),
            TestFile(
                "tests/component/streaming/test_model_validation.py",
                "Model Validation",
                TestCategory.CORE,
                TestSpeed.MEDIUM,
                "uv run python -m pytest tests/component/streaming/test_model_validation.py -v",
                45,
                description="Pydantic model validation and error handling",
            ),
            TestFile(
                "tests/component/streaming/test_cancellation_core.py",
                "Cancellation Core",
                TestCategory.CORE,
                TestSpeed.SLOW,
                "uv run python -m pytest tests/component/streaming/test_cancellation_core.py -v",
                60,
                description="Task cancellation mechanisms",
            ),
            TestFile(
                "tests/component/streaming/test_vision_functionality.py",
                "Vision Processing",
                TestCategory.CORE,
                TestSpeed.SLOW,
                "uv run python -m pytest tests/component/streaming/test_vision_functionality.py -v",
                90,
                description="Image processing and vision capabilities",
            ),
            # Knowledge Base Tests
            TestFile(
                "tests/integration/knowledge_integration/test_advanced_search_features.py",
                "Search Features",
                TestCategory.KNOWLEDGE,
                TestSpeed.SLOW,
                "uv run python -m pytest tests/integration/knowledge_integration/test_advanced_search_features.py -v",
                150,
                description="Advanced search functionality",
            ),
            TestFile(
                "tests/integration/knowledge_integration/test_knowledge_base_search_integration.py",
                "Multi-KB Retrieval",
                TestCategory.KNOWLEDGE,
                TestSpeed.SLOW,
                (
                    "uv run python -m pytest "
                    "tests/integration/knowledge_integration/test_knowledge_base_search_integration.py -v"
                ),
                150,
                description="Multi-knowledge base retrieval",
            ),
            # Integration Tests
            TestFile(
                "tests/e2e/system_scenarios/test_integration_mock.py",
                "Mock Integration",
                TestCategory.E2E,
                TestSpeed.SLOW,
                "uv run python tests/e2e/system_scenarios/test_integration_mock.py",
                90,
                parallel_safe=False,
                description="Complete framework integration with mocks",
            ),
            TestFile(
                "tests/integration/agent_workflows/test_crm_context_integration.py",
                "Salesforce Integration",
                TestCategory.INTEGRATION,
                TestSpeed.MEDIUM,
                "uv run python -m pytest tests/integration/agent_workflows/test_crm_context_integration.py -v",
                90,
                description="CRM/Salesforce integration workflows",
            ),
            TestFile(
                "tests/integration/knowledge_integration/test_knowledge_base_search_integration.py",
                "KB Search Integration",
                TestCategory.KNOWLEDGE,
                TestSpeed.MEDIUM,
                "uv run python tests/integration/knowledge_integration/test_knowledge_base_search_integration.py",
                60,
                description="End-to-end KB search flows",
            ),
            # API Tests
            TestFile(
                "tests/api/test_attachments_api.py",
                "Attachments API",
                TestCategory.API,
                TestSpeed.MEDIUM,
                "python tests/api/test_attachments_api.py",
                60,
                requires_server=True,
                description="File attachment HTTP endpoints",
            ),
            TestFile(
                "tests/api/test_cancellation_api.py",
                "Cancellation API",
                TestCategory.API,
                TestSpeed.MEDIUM,
                "python tests/api/test_cancellation_api.py",
                45,
                requires_server=True,
                description="HTTP cancellation endpoints",
            ),
            TestFile(
                "tests/api/test_universal_attachments_api.py",
                "Universal Attachments API",
                TestCategory.API,
                TestSpeed.MEDIUM,
                "python tests/api/test_universal_attachments_api.py",
                60,
                requires_server=True,
                description="Universal file handling endpoints",
            ),
            # Real/E2E Tests
            TestFile(
                "tests/e2e/system_scenarios/test_integration_openai.py",
                "OpenAI Integration",
                TestCategory.REAL,
                TestSpeed.SLOW,
                "python tests/e2e/system_scenarios/test_integration_openai.py",
                180,
                requires_api_key=True,
                parallel_safe=False,
                description="Real OpenAI API integration tests",
                markers={"real_api"},
            ),
            TestFile(
                "tests/e2e/system_scenarios/test_real_end_to_end.py",
                "Real E2E",
                TestCategory.E2E,
                TestSpeed.SLOW,
                "python tests/e2e/system_scenarios/test_real_end_to_end.py",
                180,
                requires_api_key=True,
                parallel_safe=False,
                description="End-to-end tests with real services",
                markers={"real_api"},
            ),
            TestFile(
                "tests/e2e/system_scenarios/test_production_readiness.py",
                "Production Readiness",
                TestCategory.REAL,
                TestSpeed.MEDIUM,
                "python tests/e2e/system_scenarios/test_production_readiness.py",
                60,
                requires_api_key=True,
                description="Production environment validation",
                markers={"real_api"},
            ),
        ]

        # Filter to only include tests that exist
        for test_def in test_definitions:
            if tests_root.joinpath(Path(test_def.path).relative_to("tests")).exists():
                test_files.append(test_def)
            else:
                print(f"⚠️  Test file not found: {test_def.path}")

        return test_files

    def filter_tests(
        self,
        profile: str = None,
        categories: list[str] = None,
        speeds: list[str] = None,
        markers: list[str] = None,
        exclude_markers: list[str] = None,
        **kwargs,
    ) -> list[TestFile]:
        """Filter tests based on criteria."""
        tests = self.test_files.copy()

        requires_server = kwargs.get("requires_server")
        requires_api_key = kwargs.get("requires_api_key")

        # Apply profile-based filtering first
        if profile and profile in self.config["profiles"]:
            profile_config = self.config["profiles"][profile]
            if "categories" in profile_config:
                categories = profile_config["categories"]
            if "speeds" in profile_config:
                speeds = profile_config["speeds"]
            if "exclude_markers" in profile_config:
                exclude_markers = profile_config["exclude_markers"]
            if requires_server is None and "requires_server" in profile_config:
                requires_server = profile_config["requires_server"]
            if requires_api_key is None and "requires_api_key" in profile_config:
                requires_api_key = profile_config["requires_api_key"]

            # Apply profile-specific filters
            for key, value in profile_config.items():
                if key in kwargs and kwargs[key] is None:
                    kwargs[key] = value

        # Filter by categories
        if categories:
            category_enums = [TestCategory(cat) for cat in categories]
            tests = [t for t in tests if t.category in category_enums]

        # Filter by speeds
        if speeds:
            speed_enums = [TestSpeed(speed) for speed in speeds]
            tests = [t for t in tests if t.speed in speed_enums]

        # Filter by markers
        if markers:
            tests = [t for t in tests if any(marker in t.markers for marker in markers)]

        # Exclude by markers
        if exclude_markers:
            tests = [t for t in tests if not any(marker in t.markers for marker in exclude_markers)]

        # Apply other filters
        if requires_server is not None:
            tests = [t for t in tests if t.requires_server == requires_server]

        if requires_api_key is not None:
            tests = [t for t in tests if t.requires_api_key == requires_api_key]

        if kwargs.get("parallel_safe") is not None:
            tests = [t for t in tests if t.parallel_safe == kwargs["parallel_safe"]]

        return tests

    def _categorize_for_execution(self, tests: list[TestFile]) -> tuple[list[TestFile], list[TestFile]]:
        """Separate tests into parallel-safe and sequential groups."""
        parallel_tests = [t for t in tests if t.parallel_safe and t.speed in [TestSpeed.FAST, TestSpeed.MEDIUM]]
        sequential_tests = [t for t in tests if not t.parallel_safe or t.speed in [TestSpeed.SLOW, TestSpeed.VERY_SLOW]]

        return parallel_tests, sequential_tests

    def _run_single_test(self, test_file: TestFile, timeout_multiplier: float = 1.0) -> TestResult:
        """Execute a single test file with detailed monitoring."""
        timeout = int(test_file.timeout * timeout_multiplier)
        start_time = time.time()

        try:
            command = test_file.command
            # Ensure subprocess uses the current interpreter (venv-safe).
            # Many test definitions use "python ..." which may resolve to system python.
            command = re.sub(
                r"^\s*python(\s+)",
                shlex.quote(sys.executable) + r"\1",
                command,
                count=1,
            )
            # pytest-cov is on by default via pyproject addopts. Multiple
            # pytest subprocesses running in parallel contend on the SQLite
            # coverage DB and crash with a "no such table: file" INTERNALERROR
            # even though the tests themselves pass. Turn coverage off for
            # parallel subprocess runs — run pytest with --cov directly if you
            # want coverage data.
            if re.search(r"\bpytest\b", command) and "--no-cov" not in command:
                command = re.sub(r"\bpytest\b", "pytest --no-cov", command, count=1)
            result = subprocess.run(
                command,
                shell=True,
                capture_output=True,
                text=True,
                timeout=timeout,
                cwd=os.getcwd(),
            )

            duration = time.time() - start_time

            # Parse output for specific failures
            failures = self._parse_test_failures(result.stdout + result.stderr, test_file)

            # Extract performance metrics
            metrics = self._extract_performance_metrics(result.stdout)

            status = TestStatus.PASSED if result.returncode == 0 else TestStatus.FAILED

            return TestResult(
                test_file=test_file,
                status=status,
                duration=duration,
                start_time=start_time,
                exit_code=result.returncode,
                stdout=result.stdout,
                stderr=result.stderr,
                specific_failures=failures,
                performance_metrics=metrics,
            )

        except subprocess.TimeoutExpired:
            duration = time.time() - start_time
            return TestResult(
                test_file=test_file,
                status=TestStatus.TIMEOUT,
                duration=duration,
                start_time=start_time,
                exit_code=-1,
                error_details=f"Test timed out after {timeout}s",
            )

        except (RuntimeError, OSError, ValueError) as e:
            duration = time.time() - start_time
            return TestResult(
                test_file=test_file,
                status=TestStatus.ERROR,
                duration=duration,
                start_time=start_time,
                exit_code=-1,
                error_details=str(e),
            )

    def _parse_test_failures(self, output: str, _test_file: TestFile) -> list[dict[str, Any]]:
        """Parse test output to extract specific failure information."""
        failures = []

        # Common pytest failure patterns
        pytest_patterns = [
            r"FAILED (.+?) - (.+)",
            r"ERROR (.+?) - (.+)",
            r"(.+?)::(.+?) FAILED",
        ]

        for pattern in pytest_patterns:
            matches = re.finditer(pattern, output, re.MULTILINE)
            for match in matches:
                failures.append(
                    {
                        "type": "pytest_failure",
                        "test_method": (match.group(1) if len(match.groups()) > 0 else "unknown"),
                        "error_message": (match.group(2) if len(match.groups()) > 1 else "unknown"),
                        "full_match": match.group(0),
                    }
                )

        # Custom test runner patterns (from existing runners)
        custom_patterns = [
            r"❌.*?FAILED.*?(.+)",
            r"ERROR:.*?(.+)",
            r"AssertionError:.*?(.+)",
        ]

        for pattern in custom_patterns:
            matches = re.finditer(pattern, output, re.MULTILINE)
            for match in matches:
                failures.append(
                    {
                        "type": "custom_failure",
                        "error_message": (match.group(1).strip() if len(match.groups()) > 0 else match.group(0)),
                        "full_match": match.group(0),
                    }
                )

        return failures

    def _extract_performance_metrics(self, output: str) -> dict[str, float]:
        """Extract performance metrics from test output."""
        metrics = {}

        # Look for common performance indicators
        patterns = [
            r"Duration:\s*(\d+\.?\d*)[sm]",
            r"Time:\s*(\d+\.?\d*)[sm]",
            r"Elapsed:\s*(\d+\.?\d*)[sm]",
            r"took\s*(\d+\.?\d*)[sm]",
        ]

        for pattern in patterns:
            matches = re.finditer(pattern, output, re.IGNORECASE)
            for match in matches:
                try:
                    metrics["execution_time"] = float(match.group(1))
                except (ValueError, IndexError):
                    continue

        return metrics

    def _run_tests_parallel(
        self,
        tests: list[TestFile],
        max_workers: int = 3,
        timeout_multiplier: float = 1.0,
    ) -> list[TestResult]:
        """Run tests in parallel."""
        results = []

        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            future_to_test = {executor.submit(self._run_single_test, test, timeout_multiplier): test for test in tests}

            for future in as_completed(future_to_test):
                test = future_to_test[future]
                try:
                    result = future.result()
                    results.append(result)
                except (RuntimeError, OSError, ValueError) as e:
                    # Create error result for exception
                    results.append(
                        TestResult(
                            test_file=test,
                            status=TestStatus.ERROR,
                            duration=0.0,
                            start_time=time.time(),
                            exit_code=-1,
                            error_details=f"Execution exception: {str(e)}",
                        )
                    )

        return results

    def _run_tests_sequential(
        self,
        tests: list[TestFile],
        timeout_multiplier: float = 1.0,
        progress_tracker: ProgressTracker | None = None,
    ) -> list[TestResult]:
        """Run tests sequentially with optional progress tracking."""
        results = []

        for i, test in enumerate(tests, 1):
            if progress_tracker:
                progress_tracker.start_test(test.name)

            print(f"\n🧪 Running: {test.name} ({i}/{len(tests)})")
            print(f"   Command: {test.command}")
            print(f"   Category: {test.category.value}, Speed: {test.speed.value}")
            print("   " + "=" * 60)

            result = self._run_single_test(test, timeout_multiplier)
            results.append(result)

            # Print immediate feedback
            if result.is_success:
                print(f"   ✅ PASSED ({result.duration:.1f}s)")
            else:
                print(f"   ❌ {result.status.value.upper()} ({result.duration:.1f}s)")
                if result.error_details:
                    print(f"   Error: {result.error_details}")
                if result.specific_failures:
                    print(f"   Failures: {len(result.specific_failures)}")

            if progress_tracker:
                progress_tracker.complete_test(test.name, result.is_success, result.duration)

        return results

    def run_test_suite(
        self,
        profile: str = None,
        parallel_workers: int = None,
        timeout_multiplier: float = 1.0,
        **filter_kwargs,
    ) -> TestSuite:
        """Run a complete test suite with the specified configuration."""

        # Apply default profile if none specified
        if not profile:
            profile = self.config.get("default_profile", "core")

        # Get profile configuration
        profile_config = self.config["profiles"].get(profile, {})

        # Set defaults from profile
        if parallel_workers is None:
            parallel_workers = profile_config.get("parallel_workers", 2)

        if timeout_multiplier == 1.0:
            timeout_multiplier = profile_config.get("timeout_multiplier", 1.0)

        print("\n🚀 AgentFlow Unified Test Runner")
        print("=" * 80)
        print(f"📋 Profile: {profile}")
        print(f"📝 Description: {profile_config.get('description', 'Custom configuration')}")

        # Filter tests
        tests = self.filter_tests(profile=profile, **filter_kwargs)

        if not tests:
            print("❌ No tests match the specified criteria")
            return TestSuite(name=profile, tests=[])

        print(f"🎯 Selected {len(tests)} tests for execution")

        # Show test plan
        categories = {}
        for test in tests:
            cat = test.category.value
            categories[cat] = categories.get(cat, 0) + 1

        print("\n📊 Test Plan:")
        for category, count in sorted(categories.items()):
            print(f"   {category.upper()}: {count} tests")

        # Create test suite
        suite = TestSuite(name=profile, tests=tests)
        suite.start_time = time.time()

        # Categorize tests for execution strategy
        parallel_tests, sequential_tests = self._categorize_for_execution(tests)

        print("\n⚡ Execution Strategy:")
        print(f"   Parallel: {len(parallel_tests)} tests (workers: {parallel_workers})")
        print(f"   Sequential: {len(sequential_tests)} tests")
        print(f"   Timeout multiplier: {timeout_multiplier}x")

        # Initialize progress tracker
        progress_tracker = ProgressTracker(len(tests), profile)

        try:
            # Run parallel tests first
            if parallel_tests:
                print(f"\n🏃‍♂️ Running {len(parallel_tests)} tests in parallel...")
                parallel_results = self._run_tests_parallel(parallel_tests, parallel_workers, timeout_multiplier)
                suite.results.extend(parallel_results)

                # Update progress
                for result in parallel_results:
                    progress_tracker.complete_test(result.test_file.name, result.is_success, result.duration)

            # Run sequential tests
            if sequential_tests:
                print(f"\n🐌 Running {len(sequential_tests)} tests sequentially...")
                sequential_results = self._run_tests_sequential(sequential_tests, timeout_multiplier, progress_tracker)
                suite.results.extend(sequential_results)

        finally:
            progress_tracker.finalize()

        suite.end_time = time.time()

        return suite

    def print_detailed_results(self, suite: TestSuite, verbose: bool = False):
        """Print comprehensive test results."""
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

        # Category breakdown
        category_stats = {}
        for result in suite.results:
            cat = result.test_file.category.value
            if cat not in category_stats:
                category_stats[cat] = {"passed": 0, "failed": 0, "duration": 0}

            if result.is_success:
                category_stats[cat]["passed"] += 1
            else:
                category_stats[cat]["failed"] += 1
            category_stats[cat]["duration"] += result.duration

        print("\n📂 Category Breakdown:")
        for category, stats in sorted(category_stats.items()):
            total = stats["passed"] + stats["failed"]
            rate = (stats["passed"] / total * 100) if total > 0 else 0
            print(
                f"   {category.upper():12} - {stats['passed']:2d}✅ {stats['failed']:2d}❌ "
                f"({rate:5.1f}%) {stats['duration']:6.1f}s"
            )

        # Speed breakdown
        print("\n⚡ Speed Breakdown:")
        speed_stats = {}
        for result in suite.results:
            speed = result.test_file.speed.value
            if speed not in speed_stats:
                speed_stats[speed] = {"count": 0, "total_time": 0}
            speed_stats[speed]["count"] += 1
            speed_stats[speed]["total_time"] += result.duration

        for speed, stats in sorted(speed_stats.items()):
            avg_time = stats["total_time"] / stats["count"] if stats["count"] > 0 else 0
            print(f"   {speed.upper():12} - {stats['count']:2d} tests, avg {avg_time:5.1f}s")

        # Performance summary
        print("\n⏱️  Performance Summary:")
        sorted_results = sorted(suite.results, key=lambda x: x.duration, reverse=True)
        print("   Slowest Tests:")
        for result in sorted_results[:5]:
            icon = "✅" if result.is_success else "❌"
            print(f"      {icon} {result.test_file.name:35} {result.duration:6.1f}s")

        # Failed tests detail
        failed_results = [r for r in suite.results if not r.is_success]
        if failed_results:
            print(f"\n❌ FAILED TESTS DETAIL ({len(failed_results)} failures):")
            for i, result in enumerate(failed_results, 1):
                print(f"\n   {i}. {result.test_file.name}")
                print(f"      Status: {result.status.value}")
                print(f"      Duration: {result.duration:.1f}s")
                print(f"      Command: {result.test_file.command}")

                if result.error_details:
                    print(f"      Error: {result.error_details}")

                if result.specific_failures:
                    print(f"      Specific Failures ({len(result.specific_failures)}):")
                    for j, failure in enumerate(result.specific_failures[:3], 1):
                        print(f"         {j}. {failure.get('error_message', 'Unknown error')}")

                if verbose and result.stderr:
                    print("      Stderr:")
                    for line in result.stderr.split("\n")[:5]:
                        if line.strip():
                            print(f"         {line}")

        # Rerun instructions
        if failed_results:
            print("\n🔄 TO RERUN FAILED TESTS:")
            print("=" * 50)
            categories = {r.test_file.category.value for r in failed_results}
            for category in sorted(categories):
                print(f"   uv run python tests/runners/unified_test_runner.py --{category}")

        # Performance warnings
        thresholds = self.config.get("performance_thresholds", {})
        slow_tests = []
        for result in suite.results:
            threshold = thresholds.get(result.test_file.category.value, 60.0)
            if result.duration > threshold:
                slow_tests.append(result)

        if slow_tests:
            print(f"\n⚠️  PERFORMANCE WARNINGS ({len(slow_tests)} slow tests):")
            for result in slow_tests:
                threshold = thresholds.get(result.test_file.category.value, 60.0)
                print(f"   📈 {result.test_file.name}: {result.duration:.1f}s (threshold: {threshold:.1f}s)")

        # Final status
        if suite.failed == 0 and suite.errors == 0 and suite.timeouts == 0:
            print("\n🎉 ALL TESTS PASSED!")
        else:
            failures = suite.failed + suite.errors + suite.timeouts
            print(f"\n⚠️  {failures} TEST(S) FAILED")
            print("   Please review the detailed failure analysis above")

    def save_results(self, suite: TestSuite, save_baseline: bool = False) -> str:
        """Save test results to JSON file."""
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        filename = self.results_dir / f"test_results_{suite.name}_{timestamp}.json"

        results_data = {
            "suite_name": suite.name,
            "timestamp": datetime.now().isoformat(),
            "duration": suite.duration,
            "summary": {
                "total_tests": suite.total_tests,
                "passed": suite.passed,
                "failed": suite.failed,
                "errors": suite.errors,
                "timeouts": suite.timeouts,
                "success_rate": suite.success_rate,
            },
            "results": [
                {
                    "name": r.test_file.name,
                    "path": r.test_file.path,
                    "category": r.test_file.category.value,
                    "speed": r.test_file.speed.value,
                    "status": r.status.value,
                    "duration": r.duration,
                    "exit_code": r.exit_code,
                    "specific_failures": r.specific_failures,
                    "performance_metrics": r.performance_metrics,
                    "error_details": r.error_details,
                }
                for r in suite.results
            ],
        }

        with open(filename, "w") as f:
            json.dump(results_data, f, indent=2)

        print(f"\n💾 Test results saved to: {filename}")

        # Save as baseline if requested
        if save_baseline:
            self.save_baseline(suite)

        return str(filename)

    def save_baseline(self, suite: TestSuite):
        """Save current results as performance baseline."""
        baseline_data = {
            "timestamp": datetime.now().isoformat(),
            "suite_name": suite.name,
            "performance": {result.test_file.name: result.duration for result in suite.results if result.is_success},
            "categories": {
                category: [
                    result.duration
                    for result in suite.results
                    if result.test_file.category.value == category and result.is_success
                ]
                for category in {r.test_file.category.value for r in suite.results}
            },
        }

        with open(self.baseline_file, "w") as f:
            json.dump(baseline_data, f, indent=2)

        print(f"📊 Performance baseline saved to: {self.baseline_file}")

    def compare_with_baseline(self, suite: TestSuite) -> dict[str, Any] | None:
        """Compare current results with saved baseline."""
        if not self.baseline_file.exists():
            print("⚠️  No baseline file found for comparison")
            return None

        try:
            with open(self.baseline_file) as f:
                baseline = json.load(f)

            comparison = {
                "baseline_date": baseline.get("timestamp"),
                "current_date": datetime.now().isoformat(),
                "performance_changes": {},
            }

            baseline_perf = baseline.get("performance", {})
            current_perf = {r.test_file.name: r.duration for r in suite.results if r.is_success}

            for test_name in set(baseline_perf.keys()) | set(current_perf.keys()):
                baseline_time = baseline_perf.get(test_name)
                current_time = current_perf.get(test_name)

                if baseline_time and current_time:
                    change_pct = ((current_time - baseline_time) / baseline_time) * 100
                    comparison["performance_changes"][test_name] = {
                        "baseline": baseline_time,
                        "current": current_time,
                        "change_percent": change_pct,
                        "status": ("faster" if change_pct < -5 else "slower" if change_pct > 5 else "similar"),
                    }

            # Print comparison summary
            if comparison["performance_changes"]:
                print("\n🔄 Performance Comparison with Baseline:")
                significant_changes = {
                    k: v for k, v in comparison["performance_changes"].items() if abs(v["change_percent"]) > 10
                }

                if significant_changes:
                    print("   Significant Changes (>10%):")
                    for test_name, change in significant_changes.items():
                        icon = "📉" if change["status"] == "faster" else "📈"
                        print(
                            f"      {icon} {test_name}: {change['change_percent']:+.1f}% "
                            f"({change['baseline']:.1f}s → {change['current']:.1f}s)"
                        )
                else:
                    print("   ✅ No significant performance regressions detected")

            return comparison

        except (RuntimeError, OSError, ValueError) as e:
            print(f"⚠️  Failed to compare with baseline: {e}")
            return None


def main():
    """Main entry point with comprehensive CLI."""
    parser = argparse.ArgumentParser(
        description="AgentFlow Unified Test Runner",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  uv run python tests/runners/unified_test_runner.py                         # Default profile
  uv run python tests/runners/unified_test_runner.py --profile quick         # Fast tests only
  uv run python tests/runners/unified_test_runner.py --profile ci            # CI-suitable tests
  uv run python tests/runners/unified_test_runner.py --profile full          # Comprehensive suite
  uv run python tests/runners/unified_test_runner.py --unit --core           # Specific categories
  uv run python tests/runners/unified_test_runner.py --parallel 4            # Custom parallelism
  uv run python tests/runners/unified_test_runner.py --save-baseline         # Save performance baseline
  uv run python tests/runners/unified_test_runner.py --compare-baseline      # Compare with baseline
        """,
    )

    # Profile options
    parser.add_argument(
        "--profile",
        choices=[
            "quick",
            "core",
            "integration",
            "ci",
            "full",
            "real",
            "search_fixes",
            "knowledge_baseline",
            "baseline",
            "smoke",
            "security",
            "performance",
        ],
        help="Predefined test profile to run",
    )

    # Category filters
    parser.add_argument("--unit", action="store_true", help="Include unit tests")
    parser.add_argument("--core", action="store_true", help="Include core tests")
    parser.add_argument("--integration", action="store_true", help="Include integration tests")
    parser.add_argument("--api", action="store_true", help="Include API tests")
    parser.add_argument("--knowledge", action="store_true", help="Include knowledge tests")
    parser.add_argument("--evaluation", action="store_true", help="Include evaluation tests")
    parser.add_argument("--real", action="store_true", help="Include real API tests")
    parser.add_argument("--e2e", action="store_true", help="Include end-to-end tests")

    # Speed filters
    parser.add_argument("--fast", action="store_true", help="Include fast tests only")
    parser.add_argument("--medium", action="store_true", help="Include medium speed tests")
    parser.add_argument("--slow", action="store_true", help="Include slow tests")
    parser.add_argument("--very-slow", action="store_true", help="Include very slow tests")

    # Execution options
    parser.add_argument(
        "--parallel",
        type=int,
        metavar="N",
        help="Number of parallel workers (default: profile-dependent)",
    )
    parser.add_argument(
        "--timeout-multiplier",
        type=float,
        default=1.0,
        help="Timeout multiplier for all tests",
    )
    parser.add_argument("--sequential", action="store_true", help="Force sequential execution")

    # Filter options
    parser.add_argument("--no-api-key", action="store_true", help="Exclude tests requiring API keys")
    parser.add_argument(
        "--no-server",
        action="store_true",
        help="Exclude tests requiring running server",
    )
    parser.add_argument(
        "--markers",
        nargs="+",
        metavar="MARKER",
        help="Include tests with specific markers",
    )
    parser.add_argument(
        "--exclude-markers",
        nargs="+",
        metavar="MARKER",
        help="Exclude tests with specific markers",
    )

    # Output options
    parser.add_argument("--verbose", "-v", action="store_true", help="Verbose output")
    parser.add_argument("--json", action="store_true", help="JSON output for CI/CD")
    parser.add_argument("--save-results", action="store_true", help="Save results to file")
    parser.add_argument(
        "--save-baseline",
        action="store_true",
        help="Save current results as performance baseline",
    )
    parser.add_argument(
        "--compare-baseline",
        action="store_true",
        help="Compare results with saved baseline",
    )

    # Configuration
    parser.add_argument("--config", metavar="FILE", help="Path to configuration file")

    # Special modes
    parser.add_argument("--list-tests", action="store_true", help="List available tests and exit")
    parser.add_argument("--list-profiles", action="store_true", help="List available profiles and exit")

    args = parser.parse_args()

    # Check working directory
    if not Path("tests").exists():
        print("❌ Error: tests directory not found")
        print("   Please run from the agentflow root directory")
        sys.exit(1)

    # Initialize runner
    runner = UnifiedTestRunner(args.config)

    # Handle special modes
    if args.list_profiles:
        print("📋 Available Test Profiles:")
        for profile_name, profile_config in runner.config["profiles"].items():
            print(f"   {profile_name:12} - {profile_config.get('description', 'No description')}")
        sys.exit(0)

    if args.list_tests:
        print("📋 Available Tests:")
        for test in runner.test_files:
            markers_str = f" [{', '.join(test.markers)}]" if test.markers else ""
            print(f"   {test.name:30} {test.category.value:12} {test.speed.value:10}{markers_str}")
        sys.exit(0)

    # Build filter criteria
    categories = []
    speeds = []

    # Collect category filters
    if args.unit:
        categories.append("unit")
    if args.core:
        categories.append("core")
    if args.integration:
        categories.append("integration")
    if args.api:
        categories.append("api")
    if args.knowledge:
        categories.append("knowledge")
    if args.evaluation:
        categories.append("evaluation")
    if args.real:
        categories.append("real")
    if args.e2e:
        categories.append("e2e")

    # Collect speed filters
    if args.fast:
        speeds.append("fast")
    if args.medium:
        speeds.append("medium")
    if args.slow:
        speeds.append("slow")
    if args.very_slow:
        speeds.append("very_slow")

    # Set parallel workers
    parallel_workers = args.parallel
    if args.sequential:
        parallel_workers = 1

    # Build filter kwargs
    filter_kwargs = {}
    if categories:
        filter_kwargs["categories"] = categories
    if speeds:
        filter_kwargs["speeds"] = speeds
    if args.markers:
        filter_kwargs["markers"] = args.markers
    if args.exclude_markers:
        filter_kwargs["exclude_markers"] = args.exclude_markers
    if args.no_api_key:
        filter_kwargs["requires_api_key"] = False
    if args.no_server:
        filter_kwargs["requires_server"] = False

    try:
        # Run test suite
        suite = runner.run_test_suite(
            profile=args.profile,
            parallel_workers=parallel_workers,
            timeout_multiplier=args.timeout_multiplier,
            **filter_kwargs,
        )

        # Print results
        runner.print_detailed_results(suite, args.verbose)

        # Compare with baseline if requested
        if args.compare_baseline:
            runner.compare_with_baseline(suite)

        # Save results if requested
        if args.save_results or args.save_baseline or args.json:
            results_file = runner.save_results(suite, args.save_baseline)

            if args.json:
                print(f"\n📄 JSON results available in: {results_file}")

        # Exit with appropriate code
        exit_code = 0 if suite.passed == suite.total_tests else 1
        sys.exit(exit_code)

    except KeyboardInterrupt:
        print("\n\n⚠️  Test execution interrupted by user")
        sys.exit(130)
    except (ConnectionError, TimeoutError) as e:
        print(f"\n💥 CRITICAL ERROR: {e}")
        import traceback

        traceback.print_exc()
        sys.exit(1)


if __name__ == "__main__":
    main()
