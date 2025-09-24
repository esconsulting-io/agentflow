#!/usr/bin/env python3
"""
🎯 Knowledge Framework Integration Test Runner

Comprehensive test runner that executes all integration testing tools
and provides unified reporting for the knowledge framework.

Usage:
    python integration_test_runner.py --all              # Run all tests
    python integration_test_runner.py --pipeline         # Pipeline tests only
    python integration_test_runner.py --contracts        # Contract verification only
    python integration_test_runner.py --data-inspect     # Data inspection only
"""

import argparse
import asyncio
import json
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

# Add framework to path
sys.path.insert(0, str(Path(__file__).parent.parent.parent.parent))


class IntegrationTestRunner:
    """Comprehensive integration test runner for the knowledge framework."""

    def __init__(self):
        self.results = {}
        self.start_time = None

    async def run_all_tests(self) -> dict[str, Any]:
        """Run complete integration test suite."""
        self.start_time = time.time()

        print("🚀 Knowledge Framework Integration Test Suite")
        print("=" * 70)

        # Test 1: Data Flow Inspection
        print("\n🔍 PHASE 1: Data Flow Inspection")
        await self.run_data_inspection_tests()

        # Test 2: Contract Verification
        print("\n🔗 PHASE 2: Contract Verification")
        await self.run_contract_verification_tests()

        # Test 3: Pipeline Integration
        print("\n🔄 PHASE 3: Pipeline Integration Testing")
        await self.run_pipeline_integration_tests()

        # Test 4: Unit Integration Tests
        print("\n🧪 PHASE 4: Unit Integration Tests")
        await self.run_unit_integration_tests()

        # Generate comprehensive report
        self.generate_comprehensive_report()

        return self.results

    async def run_data_inspection_tests(self):
        """Run data inspection tests."""
        from tools.data_inspector import DataInspector

        print("   Inspecting component data structures...")

        inspector = DataInspector()
        test_results = {}

        # Test metadata extractor
        try:
            result = inspector.inspect(
                "metadata_extractor", content="# Test\n\nContent"
            )
            test_results["metadata_extractor"] = {
                "success": True,
                "data": result is not None,
            }
        except Exception as e:
            test_results["metadata_extractor"] = {"success": False, "error": str(e)}

        # Test chunking strategies
        for strategy in ["recursive", "markdown"]:
            try:
                result = inspector.inspect(
                    "chunker", strategy=strategy, input_text="# Test\n\nContent"
                )
                test_results[f"chunker_{strategy}"] = {
                    "success": True,
                    "chunks": len(result) if result else 0,
                }
            except Exception as e:
                test_results[f"chunker_{strategy}"] = {
                    "success": False,
                    "error": str(e),
                }

        self.results["data_inspection"] = test_results
        successful = sum(1 for r in test_results.values() if r["success"])
        print(f"   ✅ {successful}/{len(test_results)} data inspections passed")

    async def run_contract_verification_tests(self):
        """Run contract verification tests."""
        from tools.contract_verifier import ContractVerifier

        print("   Verifying component contracts...")

        verifier = ContractVerifier()
        results = verifier.verify_all_contracts()

        # Convert to our format
        test_results = {}
        for result in results:
            component = result["component"]
            test_results[component] = {
                "status": result["status"],
                "success": result["status"] == "PASS",
            }
            if "error" in result:
                test_results[component]["error"] = result["error"]

        self.results["contract_verification"] = test_results

        successful = sum(1 for r in test_results.values() if r["success"])
        print(f"   ✅ {successful}/{len(test_results)} contracts verified")

    async def run_pipeline_integration_tests(self):
        """Run pipeline integration tests."""
        from tools.pipeline_tester import PipelineTester

        print("   Testing pipeline integration...")

        tester = PipelineTester()
        results = await tester.run_comprehensive_test()

        # Extract summary
        summary = results.get("_summary", {})
        test_results = {
            "strategies_tested": summary.get("strategies_tested", 0),
            "total_tests": summary.get("total_tests", 0),
            "successful_tests": summary.get("successful_tests", 0),
            "success_rate": summary.get("success_rate", 0),
            "duration": summary.get("total_duration", 0),
            "issues": summary.get("issues", []),
        }

        self.results["pipeline_integration"] = test_results

        success_rate = test_results["success_rate"]
        print(f"   Pipeline Integration: {success_rate:.1f}% success rate")

    async def run_unit_integration_tests(self):
        """Run unit integration tests via pytest."""
        print("   Running unit integration test suite...")

        # Run the integration test file
        test_file = (
            Path(__file__).parent.parent.parent
            / "tests"
            / "core"
            / "test_knowledge_integration.py"
        )

        if not test_file.exists():
            self.results["unit_integration"] = {
                "success": False,
                "error": f"Test file not found: {test_file}",
            }
            print("   ❌ Integration test file not found")
            return

        # Run pytest on the integration tests
        try:
            result = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "pytest",
                    str(test_file),
                    "--tb=line",  # Shorter traceback
                    "-q",  # Quiet mode
                    "--disable-warnings",
                ],
                capture_output=True,
                text=True,
                timeout=300,
            )  # 5 minute timeout

            # Parse results
            success = result.returncode == 0
            test_results = {
                "success": success,
                "return_code": result.returncode,
                "stdout": result.stdout,
                "stderr": result.stderr,
            }

            # Extract test counts from output
            if success:
                # Try to parse test counts
                lines = result.stdout.strip().split("\n")
                for line in lines:
                    if "passed" in line and "failed" in line:
                        # Parse something like "10 passed, 0 failed"
                        parts = line.split(",")
                        passed = int(parts[0].split()[0]) if "passed" in parts[0] else 0
                        failed = (
                            int(parts[1].split()[0])
                            if len(parts) > 1 and "failed" in parts[1]
                            else 0
                        )
                        test_results["passed"] = passed
                        test_results["failed"] = failed
                        break

            self.results["unit_integration"] = test_results

            if success:
                passed = test_results.get("passed", "unknown")
                print(f"   ✅ Unit integration tests passed ({passed} tests)")
            else:
                print("   ❌ Unit integration tests failed")

        except subprocess.TimeoutExpired:
            self.results["unit_integration"] = {
                "success": False,
                "error": "Tests timed out after 5 minutes",
            }
            print("   ⏰ Unit integration tests timed out")

        except Exception as e:
            self.results["unit_integration"] = {"success": False, "error": str(e)}
            print(f"   ❌ Unit integration tests error: {e}")

    def generate_comprehensive_report(self):
        """Generate and display comprehensive test report."""
        total_duration = time.time() - self.start_time

        print("\n" + "=" * 70)
        print("📊 COMPREHENSIVE INTEGRATION TEST REPORT")
        print("=" * 70)

        # Overall status
        all_passed = all(
            phase_results.get("success", False)
            for phase_results in self.results.values()
            if isinstance(phase_results, dict)
        )

        # Phase summaries
        print("\n🎯 TEST PHASES")
        phases = [
            ("Data Inspection", "data_inspection"),
            ("Contract Verification", "contract_verification"),
            ("Pipeline Integration", "pipeline_integration"),
            ("Unit Integration", "unit_integration"),
        ]

        for phase_name, phase_key in phases:
            if phase_key in self.results:
                results = self.results[phase_key]

                if phase_key == "pipeline_integration":
                    success_rate = results.get("success_rate", 0)
                    total_tests = results.get("total_tests", 0)
                    successful = results.get("successful_tests", 0)
                    success_rate = (
                        (successful / total_tests * 100) if total_tests > 0 else 0
                    )
                    print(
                        f"   {phase_name}: {successful}/{total_tests} tests passed ({success_rate:.1f}%)"
                    )
                elif phase_key == "unit_integration":
                    if results.get("success", False):
                        passed = results.get("passed", "unknown")
                        print(f"   {phase_name}: ✅ PASSED ({passed} tests)")
                    else:
                        print(f"   {phase_name}: ❌ FAILED")
                else:
                    # Count successful sub-tests
                    if isinstance(results, dict):
                        successful = sum(
                            1 for r in results.values() if r.get("success", False)
                        )
                        total = len(results)
                        status = (
                            "✅"
                            if successful == total
                            else "⚠️" if successful > 0 else "❌"
                        )
                        print(f"   {phase_name}: {status} {successful}/{total} passed")

        # Performance metrics
        print("\n⏱️  PERFORMANCE")
        print(f"   Total Duration: {total_duration:.2f}s")
        if "pipeline_integration" in self.results:
            pipeline_duration = self.results["pipeline_integration"].get("duration", 0)
            print(f"   Pipeline Duration: {pipeline_duration:.2f}s")
        # Issues summary
        all_issues = []
        for phase_results in self.results.values():
            if isinstance(phase_results, dict):
                issues = phase_results.get("issues", [])
                all_issues.extend(issues)

        if all_issues:
            print("\n⚠️  TOP ISSUES")  # Group issues
            issue_counts = {}
            for issue in all_issues:
                issue_counts[issue] = issue_counts.get(issue, 0) + 1

            for issue, count in sorted(
                issue_counts.items(), key=lambda x: x[1], reverse=True
            )[:5]:
                print(f"   {count}x: {issue[:60]}...")

        # Recommendations
        print("\n💡 RECOMMENDATIONS")
        success_rates = {}

        if "pipeline_integration" in self.results:
            success_rates["pipeline"] = self.results["pipeline_integration"].get(
                "success_rate", 0
            )

        if "unit_integration" in self.results:
            unit_results = self.results["unit_integration"]
            if unit_results.get("success") and "passed" in unit_results:
                # Estimate success rate (simplified)
                success_rates["unit"] = 100.0  # Assume success if tests passed

        avg_success = (
            sum(success_rates.values()) / len(success_rates) if success_rates else 0
        )

        if avg_success >= 95:
            print("   🎉 EXCELLENT: All systems working correctly")
            print("   ✅ Ready for production deployment")
        elif avg_success >= 80:
            print("   ⚠️  GOOD: Minor issues need attention")
            print("   🔧 Review and fix reported issues before deployment")
        else:
            print("   ❌ CRITICAL: Major issues detected")
            print("   🛠️  Immediate fixes required before proceeding")

        # Export results
        self.export_results()

    def export_results(self):
        """Export test results to JSON file."""
        output_file = Path(__file__).parent / "integration_test_results.json"

        # Add metadata
        export_data = {
            "timestamp": time.time(),
            "duration": time.time() - self.start_time,
            "results": self.results,
        }

        try:
            with open(output_file, "w") as f:
                json.dump(export_data, f, indent=2, default=str)
            print(f"\n💾 Results exported to: {output_file}")
        except Exception as e:
            print(f"\n❌ Could not export results: {e}")

    async def run_specific_tests(self, test_types: list[str]):
        """Run only specified test types."""
        self.start_time = time.time()

        print(f"🎯 Running specific integration tests: {', '.join(test_types)}")
        print("=" * 60)

        for test_type in test_types:
            if test_type == "data-inspect":
                print("\n🔍 Running Data Inspection Tests")
                await self.run_data_inspection_tests()

            elif test_type == "contracts":
                print("\n🔗 Running Contract Verification Tests")
                await self.run_contract_verification_tests()

            elif test_type == "pipeline":
                print("\n🔄 Running Pipeline Integration Tests")
                await self.run_pipeline_integration_tests()

            elif test_type == "unit":
                print("\n🧪 Running Unit Integration Tests")
                await self.run_unit_integration_tests()

        self.generate_comprehensive_report()


async def main():
    parser = argparse.ArgumentParser(
        description="Knowledge Framework Integration Test Runner"
    )
    parser.add_argument("--all", action="store_true", help="Run all integration tests")
    parser.add_argument(
        "--data-inspect", action="store_true", help="Run data inspection tests"
    )
    parser.add_argument(
        "--contracts", action="store_true", help="Run contract verification tests"
    )
    parser.add_argument(
        "--pipeline", action="store_true", help="Run pipeline integration tests"
    )
    parser.add_argument(
        "--unit", action="store_true", help="Run unit integration tests"
    )

    args = parser.parse_args()

    runner = IntegrationTestRunner()

    # Determine which tests to run
    if args.all:
        await runner.run_all_tests()
    else:
        test_types = []
        if args.data_inspect:
            test_types.append("data-inspect")
        if args.contracts:
            test_types.append("contracts")
        if args.pipeline:
            test_types.append("pipeline")
        if args.unit:
            test_types.append("unit")

        if test_types:
            await runner.run_specific_tests(test_types)
        else:
            print("❌ Specify test types or use --all")
            print("Available: --data-inspect, --contracts, --pipeline, --unit")


if __name__ == "__main__":
    asyncio.run(main())
