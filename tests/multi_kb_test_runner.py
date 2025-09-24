#!/usr/bin/env python3
"""
Multi-Knowledge Base Test Runner

This script provides comprehensive testing for multi-knowledge base functionality
to verify that the retrieval tool searches across all registered KBs.

Part of the AgentFlow test suite - centralized testing for multi-KB features.

Usage:
    python3 tests/multi_kb_test_runner.py                    # Run all multi-KB tests
    python3 tests/multi_kb_test_runner.py --quick           # Run only critical tests
    python3 tests/multi_kb_test_runner.py --verbose         # Show detailed output
"""

import argparse
import subprocess
import sys
from pathlib import Path


def run_command(command, description, timeout=60):
    """Run a command and return success status"""
    print(f"\n{'='*60}")
    print(f"🧪 {description}")
    print(f"{'='*60}")
    print(f"Command: {command}")
    print()

    try:
        # Ensure we run from the agentflow root directory
        root_dir = Path(__file__).parent.parent

        result = subprocess.run(
            command,
            shell=True,
            capture_output=False,
            text=True,
            timeout=timeout,
            cwd=root_dir,
        )

        success = result.returncode == 0
        status = "✅ PASSED" if success else "❌ FAILED"
        print(f"\n{status}: {description}")
        return success

    except subprocess.TimeoutExpired:
        print(f"\n⏰ TIMEOUT: {description} (>{timeout}s)")
        return False
    except Exception as e:
        print(f"\n💥 ERROR: {description} - {e}")
        return False


def run_multi_kb_tests(quick=False, verbose=False):
    """Run multi-KB tests and return success status"""

    print("🚀 Multi-Knowledge Base Test Suite")
    print("=" * 60)
    print("Testing multi-KB search functionality to ensure")
    print("the retrieval tool searches ALL registered knowledge bases")

    results = []

    if quick:
        # Quick tests - only the most critical ones
        tests = [
            (
                "python3 -m pytest tests/core/test_multi_kb_retrieval.py::TestMultiKBRetrieval::test_retrieval_tool_searches_all_kbs -v",
                "Critical: Retrieval Tool Multi-KB Search",
                30,
            ),
            (
                "python3 -m pytest tests/core/test_multi_kb_retrieval.py::TestRetrievalToolIntegration::test_mt_product_highlights_search -v",
                "Specific Issue: MT Product Highlights Search",
                30,
            ),
        ]
    else:
        # Full test suite
        tests = [
            (
                "python3 tests/core/test_multi_kb_search.py --verbose",
                "Standalone Multi-KB Search Tests",
                120,
            ),
            (
                "python3 -m pytest tests/core/test_multi_kb_retrieval.py -v",
                "Pytest Multi-KB Retrieval Tests",
                60,
            ),
            (
                "python3 -m pytest tests/core/test_multi_kb_retrieval.py::TestMultiKBRetrieval::test_retrieval_tool_searches_all_kbs -v",
                "Critical Test: Retrieval Tool Searches All KBs",
                30,
            ),
        ]

    # Run tests
    for command, description, timeout in tests:
        if verbose:
            command += " --verbose" if "pytest" not in command else " -s"

        success = run_command(command, description, timeout)
        results.append((description, success))

    # Summary
    print(f"\n{'='*60}")
    print("📊 MULTI-KB TEST SUMMARY")
    print(f"{'='*60}")

    passed = sum(1 for _, success in results if success)
    total = len(results)

    for description, success in results:
        status = "✅" if success else "❌"
        print(f"{status} {description}")

    print(f"\nResults: {passed}/{total} tests passed")

    if passed == total:
        print("\n🎉 ALL MULTI-KB TESTS PASSED!")
        print("✅ Retrieval tool should now search across ALL knowledge bases")
        return True
    else:
        print(f"\n💀 {total - passed} MULTI-KB TESTS FAILED!")
        print("❌ Multi-KB search functionality needs attention")
        return False


def main():
    parser = argparse.ArgumentParser(description="Multi-KB Test Runner")
    parser.add_argument("--quick", action="store_true", help="Run only critical tests")
    parser.add_argument(
        "--verbose", "-v", action="store_true", help="Show verbose output"
    )

    args = parser.parse_args()

    success = run_multi_kb_tests(quick=args.quick, verbose=args.verbose)
    return 0 if success else 1


if __name__ == "__main__":
    sys.exit(main())
