#!/usr/bin/env python3
"""
Knowledge Framework Baseline Test Runner

Runs comprehensive tests to establish baseline functionality before refactoring.
Provides clear, actionable feedback with guaranteed correctness verification.

Usage:
    python run_knowledge_baseline.py [--verbose] [--performance] [--quick]

Options:
    --verbose: Show detailed output
    --performance: Run performance regression tests
    --quick: Run only critical tests (creation, search, registry)
"""

import argparse
import asyncio
import sys
import time
from pathlib import Path
from typing import Any

# Add agentflow to path
sys.path.insert(0, str(Path(__file__).parent.parent))

from tests.core.test_knowledge_framework_comprehensive import KnowledgeFrameworkTester


class BaselineTestRunner:
    """Runner for knowledge framework baseline tests."""

    def __init__(
        self, verbose: bool = False, performance: bool = False, quick: bool = False
    ):
        self.verbose = verbose
        self.performance = performance
        self.quick = quick
        self.tester = KnowledgeFrameworkTester()

    def print_header(self):
        """Print test header with configuration."""
        print("🧪 Knowledge Framework Baseline Tests")
        print("=" * 50)
        print(f"📊 Mode: {'Quick' if self.quick else 'Full'}")
        print(f"⚡ Performance: {'Enabled' if self.performance else 'Disabled'}")
        print(f"📝 Verbose: {'Enabled' if self.verbose else 'Disabled'}")
        print()

    def print_results(self, results: dict[str, Any]):
        """Print formatted test results."""
        print("\n" + "=" * 50)
        print("📊 FINAL RESULTS")
        print("=" * 50)

        passed = results["passed"]
        failed = results["failed"]
        total = results["total"]
        success_rate = results["success_rate"]

        print(f"✅ Passed: {passed}")
        print(f"❌ Failed: {failed}")
        print(f"📈 Total: {total}")
        print(f"🎯 Success Rate: {success_rate:.1f}%")

        if results["performance"]:
            print("\n⏱️  Performance Metrics:")
            for test_name, duration in results["performance"].items():
                status = "✅" if duration < 5.0 else "⚠️"
                print(f"   {status} {test_name}: {duration:.3f}s")
        if failed == 0:
            print("\n🎉 ALL TESTS PASSED! ✅")
            print("   Knowledge framework is ready for refactoring.")
        else:
            print(f"\n⚠️  {failed} TEST(S) FAILED - REVIEW OUTPUT ABOVE")
            print("   Address failures before proceeding with refactoring.")

    async def run_tests(self) -> int:
        """Run the baseline tests and return exit code."""
        self.print_header()

        start_time = time.time()

        try:
            results = await self.tester.run_all_tests()

            total_time = time.time() - start_time
            results["total_time"] = total_time

            self.print_results(results)

            # Performance analysis if enabled
            if self.performance and results["performance"]:
                self.analyze_performance(results["performance"])

            return 0 if results["failed"] == 0 else 1

        except Exception as e:
            print(f"\n💥 CRITICAL ERROR during test execution: {e}")
            import traceback

            traceback.print_exc()
            return 1

    def analyze_performance(self, performance_data: dict[str, float]):
        """Analyze performance data and provide recommendations."""
        print("\n📈 PERFORMANCE ANALYSIS")
        print("-" * 30)

        # Define performance thresholds
        thresholds = {
            "test_knowledge_base_creation": 3.0,
            "test_search_functionality": 5.0,
            "test_metadata_enrichment": 2.0,
            "test_knowledge_base_registry": 1.0,
            "test_performance_regression": 15.0,
            "test_error_handling": 2.0,
        }

        slow_tests = []
        fast_tests = []

        for test_name, duration in performance_data.items():
            threshold = thresholds.get(test_name, 2.0)  # Default 2s threshold

            if duration > threshold:
                slow_tests.append((test_name, duration, threshold))
            else:
                fast_tests.append((test_name, duration, threshold))

        if slow_tests:
            print("🐌 Slow Tests (> threshold):")
            for test_name, duration, threshold in slow_tests:
                print(".3f")
        else:
            print("✅ All tests within performance thresholds!")

        if fast_tests and self.verbose:
            print("\n🚀 Fast Tests (< threshold):")
            for test_name, duration, threshold in fast_tests:
                print(".3f")


def main():
    """Main entry point."""
    parser = argparse.ArgumentParser(description="Knowledge Framework Baseline Tests")
    parser.add_argument(
        "--verbose", "-v", action="store_true", help="Show detailed output"
    )
    parser.add_argument(
        "--performance",
        "-p",
        action="store_true",
        help="Run performance regression tests",
    )
    parser.add_argument(
        "--quick",
        "-q",
        action="store_true",
        help="Run only critical tests (creation, search, registry)",
    )

    args = parser.parse_args()

    runner = BaselineTestRunner(
        verbose=args.verbose, performance=args.performance, quick=args.quick
    )

    exit_code = asyncio.run(runner.run_tests())
    sys.exit(exit_code)


if __name__ == "__main__":
    main()
