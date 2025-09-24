#!/usr/bin/env python3
"""
Knowledge Framework Baseline Test Runner

Provides clear, actionable feedback with guaranteed correctness verification.
Run this before any major refactoring to establish baseline functionality.

Usage:
    python run_baseline_tests.py [suite] [options]

Suites:
    baseline     - Core functionality tests (default)
    critical     - Quick validation tests
    comprehensive- All tests including performance

Options:
    --verbose    - Detailed output
    --json       - JSON output for CI/CD
    --baseline   - Store results as baseline for future comparison
    --compare    - Compare against stored baseline
"""

import argparse
import asyncio
import json
import sys
import threading
import time
from pathlib import Path
from typing import Any

import yaml

# Load environment variables from .env file
try:
    from dotenv import load_dotenv

    env_path = Path(__file__).parent.parent / ".env"
    if env_path.exists():
        load_dotenv(env_path)
        print(f"✅ Loaded environment from {env_path}")
    else:
        print(f"⚠️  .env file not found at {env_path}")
except ImportError:
    print("⚠️  python-dotenv not available, using environment variables only")

# Add agentflow to path
sys.path.insert(0, str(Path(__file__).parent.parent))

# Add knowledge framework to path
knowledge_path = Path(__file__).parent.parent / "framework" / "knowledge"
if str(knowledge_path) not in sys.path:
    sys.path.insert(0, str(knowledge_path))

from tests.core.test_knowledge_framework_comprehensive import KnowledgeFrameworkTester


class ProgressTracker:
    """Tracks test execution progress with real-time updates."""

    def __init__(self, total_tests: int, test_suite_name: str = "tests"):
        self.total_tests = total_tests
        self.completed_tests = 0
        self.failed_tests = 0
        self.current_test = None
        self.current_test_start = None
        self.suite_start_time = time.time()
        self.test_suite_name = test_suite_name
        self.last_update = 0
        self.update_interval = 2.0  # Update every 2 seconds
        self.stop_event = threading.Event()

        # Start background progress updater
        self.updater_thread = threading.Thread(
            target=self._background_updater, daemon=True
        )
        self.updater_thread.start()

    def start_test(self, test_name: str):
        """Mark the start of a test."""
        self.current_test = test_name
        self.current_test_start = time.time()
        self._print_status(f"🔍 Starting: {test_name}")

    def complete_test(self, test_name: str, success: bool, duration: float):
        """Mark a test as completed."""
        self.completed_tests += 1
        if not success:
            self.failed_tests += 1

        status_icon = "✅" if success else "❌"
        self._print_status(".3f")

        # Reset current test
        self.current_test = None
        self.current_test_start = None

    def _background_updater(self):
        """Background thread that updates progress periodically."""
        while not self.stop_event.is_set():
            current_time = time.time()
            if current_time - self.last_update >= self.update_interval:
                self._print_progress_update()
                self.last_update = current_time
            time.sleep(0.5)  # Check every 0.5 seconds

    def _print_progress_update(self):
        """Print current progress status."""
        if self.current_test and self.current_test_start:
            elapsed = time.time() - self.suite_start_time
            current_duration = time.time() - self.current_test_start

            # Calculate progress
            progress_pct = (self.completed_tests / self.total_tests) * 100

            # Estimate time remaining
            if self.completed_tests > 0:
                avg_time_per_test = elapsed / self.completed_tests
                remaining_tests = self.total_tests - self.completed_tests
                eta = remaining_tests * avg_time_per_test
                eta_str = f"{eta:.0f}s" if eta < 60 else f"{eta/60:.1f}m"
            else:
                eta_str = "unknown"

            # Create progress bar
            bar_width = 20
            filled = int(bar_width * self.completed_tests / self.total_tests)
            bar = "█" * filled + "░" * (bar_width - filled)

            print(
                f"\r[{bar}] {progress_pct:.1f}% | {self.completed_tests}/{self.total_tests} | "
                ".1f"
                ".1f",
                end="",
                flush=True,
            )

    def _print_status(self, message: str):
        """Print a status message (clears progress bar first)."""
        # Clear the progress line
        print(f"\r{' ' * 80}\r{message}")

    def finalize(self):
        """Finalize progress tracking."""
        self.stop_event.set()
        self.updater_thread.join(timeout=1.0)

        # Print final summary
        total_time = time.time() - self.suite_start_time
        print(".1f")
        if self.failed_tests == 0:
            print("🎉 All tests completed successfully!")
        else:
            print(f"⚠️  {self.failed_tests} test(s) failed")


class BaselineTestRunner:
    """Comprehensive test runner with clear feedback and baseline tracking."""

    def __init__(self, config_path: str = None):
        self.config = self.load_config(config_path)
        self.baseline_file = Path(__file__).parent / "baseline_results.json"

    def load_config(self, config_path: str | None = None) -> dict[str, Any]:
        """Load test configuration."""
        config_file = (
            config_path or Path(__file__).parent / "knowledge_test_config.yaml"
        )

        try:
            with open(config_file) as f:
                return yaml.safe_load(f)
        except Exception as e:
            print(f"Warning: Could not load config {config_file}: {e}")
            return self.get_default_config()

    def get_default_config(self) -> dict[str, Any]:
        """Default configuration if config file unavailable."""
        return {
            "test_suites": {
                "baseline": {
                    "name": "Baseline Tests",
                    "tests": [
                        "creation",
                        "search",
                        "registry",
                        "metadata",
                        "performance",
                        "errors",
                    ],
                }
            },
            "performance_thresholds": {
                "knowledge_base_creation": 3.0,
                "search_functionality": 5.0,
                "metadata_enrichment": 2.0,
                "knowledge_base_registry": 1.0,
                "performance_regression": 15.0,
                "error_handling": 2.0,
            },
        }

    def print_header(self, suite_name: str):
        """Print test header."""
        suite_config = self.config["test_suites"].get(suite_name, {})
        suite_display_name = suite_config.get("name", suite_name.title())

        print("🧪 Knowledge Framework Baseline Tests")
        print("=" * 60)
        print(f"📋 Suite: {suite_display_name}")
        print(f"🎯 Tests: {len(suite_config.get('tests', []))}")
        print(f"⚙️  Config: {self.config.get('version', '1.0')}")
        print()

    async def run_suite(self, suite_name: str, verbose: bool = False) -> dict[str, Any]:
        """Run a specific test suite."""
        suite_config = self.config["test_suites"].get(suite_name)
        if not suite_config:
            raise ValueError(f"Unknown test suite: {suite_name}")

        self.print_header(suite_name)

        tester = KnowledgeFrameworkTester()
        await tester.initialize()  # Initialize test context

        # Map config test names to actual test methods
        test_mapping = {
            "test_knowledge_base_creation": tester.test_knowledge_base_creation,
            "test_search_functionality": tester.test_search_functionality,
            "test_metadata_enrichment": tester.test_metadata_enrichment,
            "test_knowledge_base_registry": tester.test_knowledge_base_registry,
            "test_performance_regression": tester.test_performance_regression,
            "test_error_handling": tester.test_error_handling,
            # Short aliases for convenience
            "creation": tester.test_knowledge_base_creation,
            "search": tester.test_search_functionality,
            "metadata": tester.test_metadata_enrichment,
            "registry": tester.test_knowledge_base_registry,
            "performance": tester.test_performance_regression,
            "errors": tester.test_error_handling,
        }

        results = {
            "suite": suite_name,
            "timestamp": time.time(),
            "tests_run": [],
            "passed": 0,
            "failed": 0,
            "performance": {},
            "errors": [],
        }

        # Initialize progress tracker
        total_tests = len(suite_config["tests"])
        progress_tracker = ProgressTracker(total_tests, suite_name)

        try:
            for test_name in suite_config["tests"]:
                if test_name in test_mapping:
                    progress_tracker.start_test(test_name)

                    test_start = time.time()
                    success = await test_mapping[test_name](tester.context)
                    test_duration = time.time() - test_start

                    results["tests_run"].append(
                        {
                            "name": test_name,
                            "success": success,
                            "duration": test_duration,
                        }
                    )

                    if success:
                        results["passed"] += 1
                        results["performance"][test_name] = test_duration
                    else:
                        results["failed"] += 1
                        results["errors"].append(f"Failed: {test_name}")

                    progress_tracker.complete_test(test_name, success, test_duration)
                else:
                    print(f"⚠️  Unknown test: {test_name}")
                    results["errors"].append(f"Unknown test: {test_name}")

            results["total_time"] = time.time() - progress_tracker.suite_start_time
            results["success_rate"] = (
                results["passed"] / max(1, len(results["tests_run"]))
            ) * 100

        finally:
            progress_tracker.finalize()

        return results

    def print_results(self, results: dict[str, Any], verbose: bool = False):
        """Print formatted results."""
        print("\n" + "=" * 60)
        print("📊 TEST RESULTS SUMMARY")
        print("=" * 60)

        passed = results["passed"]
        failed = results["failed"]
        total = len(results["tests_run"])
        success_rate = results["success_rate"]
        total_time = results["total_time"]

        print(f"✅ Passed: {passed}")
        print(f"❌ Failed: {failed}")
        print(f"📈 Total: {total}")
        print(f"🎯 Success Rate: {success_rate:.1f}%")
        print(".3f")
        if results["performance"]:
            print("\n⏱️  Performance Metrics:")
            thresholds = self.config.get("performance_thresholds", {})
            for test_name, duration in results["performance"].items():
                threshold = thresholds.get(test_name, 2.0)
                status = "✅" if duration <= threshold else "⚠️"
                print(".3f")
        if results["errors"]:
            print("\n❌ Errors:")
            for error in results["errors"]:
                print(f"   • {error}")

        if failed == 0:
            print("\n🎉 ALL TESTS PASSED!")
            print("   ✅ Knowledge framework baseline established successfully!")
            print("   🚀 Ready for refactoring with regression protection.")
        else:
            print(f"\n⚠️  {failed} TEST(S) FAILED")
            print("   ❌ Address failures before proceeding with refactoring.")

    def save_baseline(self, results: dict[str, Any]):
        """Save results as baseline for future comparison."""
        try:
            with open(self.baseline_file, "w") as f:
                json.dump(results, f, indent=2)
            print(f"💾 Baseline saved to {self.baseline_file}")
        except Exception as e:
            print(f"⚠️  Failed to save baseline: {e}")

    def compare_with_baseline(self, current_results: dict[str, Any]) -> dict[str, Any]:
        """Compare current results with stored baseline."""
        try:
            with open(self.baseline_file) as f:
                baseline = json.load(f)

            comparison = {
                "baseline_date": baseline.get("timestamp"),
                "current_date": current_results["timestamp"],
                "performance_changes": {},
            }

            # Compare performance metrics
            baseline_perf = baseline.get("performance", {})
            current_perf = current_results.get("performance", {})

            for test_name in set(baseline_perf.keys()) | set(current_perf.keys()):
                baseline_time = baseline_perf.get(test_name)
                current_time = current_perf.get(test_name)

                if baseline_time and current_time:
                    change_pct = ((current_time - baseline_time) / baseline_time) * 100
                    comparison["performance_changes"][test_name] = {
                        "baseline": baseline_time,
                        "current": current_time,
                        "change_percent": change_pct,
                        "status": "faster" if change_pct < 0 else "slower",
                    }

            return comparison

        except FileNotFoundError:
            print("⚠️  No baseline file found for comparison")
            return {}
        except Exception as e:
            print(f"⚠️  Failed to compare with baseline: {e}")
            return {}

    def output_json(
        self, results: dict[str, Any], comparison: dict[str, Any] | None = None
    ):
        """Output results in JSON format for CI/CD."""
        output = {"results": results, "comparison": comparison, "config": self.config}

        print("\n📄 JSON Output:")
        print(json.dumps(output, indent=2))


async def main():
    """Main entry point."""
    parser = argparse.ArgumentParser(description="Knowledge Framework Baseline Tests")
    parser.add_argument(
        "suite",
        nargs="?",
        default="baseline",
        choices=["baseline", "critical", "comprehensive"],
        help="Test suite to run",
    )
    parser.add_argument("--verbose", "-v", action="store_true", help="Verbose output")
    parser.add_argument(
        "--json", "-j", action="store_true", help="JSON output for CI/CD"
    )
    parser.add_argument(
        "--baseline", "-b", action="store_true", help="Save results as baseline"
    )
    parser.add_argument(
        "--compare", "-c", action="store_true", help="Compare with stored baseline"
    )
    parser.add_argument("--config", help="Path to test config file")

    args = parser.parse_args()

    runner = BaselineTestRunner(args.config)

    try:
        # Run tests
        results = await runner.run_suite(args.suite, args.verbose)

        # Compare with baseline if requested
        comparison = None
        if args.compare:
            comparison = runner.compare_with_baseline(results)
            if comparison:
                print("\n🔄 Baseline Comparison:")
                for test_name, change in comparison.get(
                    "performance_changes", {}
                ).items():
                    status_icon = "📈" if change["status"] == "slower" else "📉"
                    print(".3f")
        # Print results
        runner.print_results(results, args.verbose)

        # Save baseline if requested
        if args.baseline:
            runner.save_baseline(results)

        # JSON output if requested
        if args.json:
            runner.output_json(results, comparison)

        # Exit with appropriate code
        exit_code = 0 if results["failed"] == 0 else 1
        sys.exit(exit_code)

    except Exception as e:
        print(f"\n💥 CRITICAL ERROR: {e}")
        import traceback

        traceback.print_exc()
        sys.exit(1)


if __name__ == "__main__":
    asyncio.run(main())
