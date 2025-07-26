#!/usr/bin/env python3
"""
Comprehensive Test Runner with Enhanced Progress Feedback

A modern, parallelized test runner that provides:
- Real-time progress updates with visual indicators
- Intelligent test categorization and dependency management
- Parallel execution for independent tests
- Detailed timing and performance metrics
- Clean, structured output with color coding
- Smart failure reporting with context
- Optional test filtering and selection
"""

import subprocess
import sys
import time
import os
import argparse
from pathlib import Path
from typing import List, Dict, Tuple, Optional, Set
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from enum import Enum
import json


class TestSpeed(Enum):
    FAST = "fast"
    MEDIUM = "medium"
    SLOW = "slow"
    VERY_SLOW = "very_slow"


class TestCategory(Enum):
    UNIT = "unit"
    CORE = "core"
    INTEGRATION = "integration"
    API = "api"
    REAL = "real"
    E2E = "e2e"


@dataclass
class TestFile:
    """Represents a single test file with metadata."""
    file_path: str
    display_name: str
    category: TestCategory
    speed: TestSpeed
    dependencies: Set[str] = None
    requires_server: bool = False
    requires_api_key: bool = False
    timeout: int = 60
    critical: bool = True
    description: str = ""

    def __post_init__(self):
        if self.dependencies is None:
            self.dependencies = set()


@dataclass
class TestResult:
    """Test execution result with detailed metrics."""
    name: str
    file_path: str
    success: bool
    duration: float
    output: str
    error_output: str = ""
    timeout_occurred: bool = False
    category: TestCategory = None
    speed: TestSpeed = None


class ComprehensiveTestRunner:
    """Enhanced test runner with intelligent categorization and parallel execution."""
    
    def __init__(self):
        self.test_files = self._define_test_suite()
        self.results: List[TestResult] = []
        self.start_time = time.time()
        self.failed_tests: List[TestResult] = []
        
    def _define_test_suite(self) -> List[TestFile]:
        """Define the complete test suite with categorization and metadata."""
        return [
            # UNIT TESTS - Fast, isolated tests
            TestFile(
                "tests/unit/test_agent_core.py",
                "Agent Core Functionality",
                TestCategory.UNIT,
                TestSpeed.FAST,
                timeout=60,
                description="Core agent functionality, tool management, sub-agents"
            ),
            TestFile(
                "tests/unit/test_tool_registration.py",
                "Tool Registration System",
                TestCategory.UNIT,
                TestSpeed.FAST,
                timeout=60,
                description="Tool decorator, global registry, agent assignment"
            ),
            TestFile(
                "tests/unit/test_endpoint_coverage.py",
                "API Endpoint Coverage",
                TestCategory.UNIT,
                TestSpeed.FAST,
                timeout=45,
                description="HTTP endpoint models and validation"
            ),
            
            # CORE FRAMEWORK TESTS - Medium speed, framework validation
            TestFile(
                "tests/core/test_json_serialization.py",
                "JSON Serialization",
                TestCategory.CORE,
                TestSpeed.FAST,
                timeout=40,
                description="Event and model serialization"
            ),
            TestFile(
                "tests/core/test_async_tool_stream.py",
                "Async Tool Streaming",
                TestCategory.CORE,
                TestSpeed.FAST,
                timeout=30,
                description="Async tool execution and event streaming"
            ),
            TestFile(
                "tests/core/test_nested_tool_events.py",
                "Nested Tool Events",
                TestCategory.CORE,
                TestSpeed.MEDIUM,
                timeout=45,
                description="Complex nested tool execution flows"
            ),
            TestFile(
                "tests/core/test_model_validation.py",
                "Model Validation",
                TestCategory.CORE,
                TestSpeed.MEDIUM,
                timeout=45,
                description="Pydantic model validation and error handling"
            ),
            TestFile(
                "tests/core/test_file_attachments.py",
                "File Attachments",
                TestCategory.CORE,
                TestSpeed.MEDIUM,
                timeout=45,
                description="File upload, processing, and attachment handling"
            ),
            TestFile(
                "tests/core/test_cancellation_core.py",
                "Cancellation System",
                TestCategory.CORE,
                TestSpeed.SLOW,
                timeout=60,
                description="Task cancellation and cleanup mechanisms"
            ),
            TestFile(
                "tests/core/test_vision_functionality.py",
                "Vision Processing",
                TestCategory.CORE,
                TestSpeed.SLOW,
                timeout=90,
                description="Image processing and vision capabilities"
            ),
            TestFile(
                "tests/core/test_knowledge_base_fundamentals.py",
                "Knowledge Base Core",
                TestCategory.CORE,
                TestSpeed.SLOW,
                timeout=90,
                description="KB operations, search, and retrieval"
            ),
            TestFile(
                "tests/core/test_search_features.py",
                "Search Features",
                TestCategory.CORE,
                TestSpeed.SLOW,
                timeout=60,
                description="Advanced search functionality and filters"
            ),
            TestFile(
                "tests/core/test_multi_kb_search.py",
                "Multi-KB Search",
                TestCategory.CORE,
                TestSpeed.SLOW,
                timeout=60,
                description="Cross-knowledge base search capabilities"
            ),
            TestFile(
                "tests/core/test_multi_kb_retrieval.py",
                "Multi-KB Retrieval",
                TestCategory.CORE,
                TestSpeed.SLOW,
                timeout=150,  # Increased for Hugging Face API rate limiting
                description="Multi-KB document retrieval and ranking"
            ),
            
            # API TESTS - Server-dependent tests
            TestFile(
                "tests/api/test_attachments_api.py",
                "Attachments API",
                TestCategory.API,
                TestSpeed.MEDIUM,
                requires_server=True,
                timeout=60,
                description="File attachment HTTP endpoints"
            ),
            TestFile(
                "tests/api/test_capability_overrides_positive.py",
                "Capability Overrides",
                TestCategory.API,
                TestSpeed.MEDIUM,
                requires_server=True,
                timeout=45,
                description="Agent capability override mechanisms"
            ),
            TestFile(
                "tests/api/test_universal_attachments_api.py",
                "Universal Attachments API",
                TestCategory.API,
                TestSpeed.MEDIUM,
                requires_server=True,
                timeout=60,
                description="Universal file handling endpoints"
            ),
            TestFile(
                "tests/api/test_cancellation_api.py",
                "Cancellation API",
                TestCategory.API,
                TestSpeed.MEDIUM,
                requires_server=True,
                timeout=45,
                description="HTTP cancellation endpoints"
            ),
            
            # INTEGRATION TESTS - Mock and isolated integration
            TestFile(
                "tests/test_integration_mock.py",
                "Mock Integration Suite",
                TestCategory.INTEGRATION,
                TestSpeed.SLOW,
                timeout=90,
                description="Complete framework integration with mocks"
            ),
            TestFile(
                "tests/test_salesforce_integration.py",
                "Salesforce Integration",
                TestCategory.INTEGRATION,
                TestSpeed.MEDIUM,
                timeout=60,
                description="Salesforce tools and sub-agent delegation"
            ),
            TestFile(
                "tests/integration/test_knowledge_base_search_integration.py",
                "KB Search Integration",
                TestCategory.INTEGRATION,
                TestSpeed.MEDIUM,
                timeout=60,
                description="End-to-end knowledge base search flows"
            ),
            
            # REAL/E2E TESTS - Require external services
            TestFile(
                "tests/test_integration_openai.py",
                "OpenAI Integration",
                TestCategory.REAL,
                TestSpeed.SLOW,
                requires_api_key=True,
                timeout=120,
                description="Real OpenAI API integration tests"
            ),
        ]
    
    def run_test_file(self, test_file: TestFile) -> TestResult:
        """Execute a single test file with timing and error handling."""
        print(f"\n🧪 Running: {test_file.display_name}")
        print(f"   File: {test_file.file_path}")
        print(f"   Category: {test_file.category.value.upper()} | Speed: {test_file.speed.value.upper()}")
        if test_file.description:
            print(f"   Info: {test_file.description}")
        print("   " + "="*50)
        
        start_time = time.time()
        
        # Prepare pytest command
        cmd = [
            'python3', '-m', 'pytest',
            test_file.file_path,
            '-v',
            '--tb=short',
            '--no-header',
            '--disable-warnings'
        ]
        
        # Add progress indication for slow tests
        if test_file.speed in [TestSpeed.SLOW, TestSpeed.VERY_SLOW]:
            print("   Progress: ", end='', flush=True)
            
            def print_dots():
                while not hasattr(print_dots, 'stop'):
                    print('.', end='', flush=True)
                    time.sleep(3)
            
            dot_thread = threading.Thread(target=print_dots)
            dot_thread.daemon = True
            dot_thread.start()
            
            try:
                result = subprocess.run(
                    cmd, 
                    capture_output=True, 
                    text=True, 
                    timeout=test_file.timeout
                )
            except subprocess.TimeoutExpired:
                duration = time.time() - start_time
                print(f"\n   ⏰ TIMEOUT ({duration:.1f}s)")
                return TestResult(
                    name=test_file.display_name,
                    file_path=test_file.file_path,
                    success=False,
                    duration=duration,
                    output="",
                    error_output=f"Test timed out after {test_file.timeout}s",
                    timeout_occurred=True,
                    category=test_file.category,
                    speed=test_file.speed
                )
            finally:
                print_dots.stop = True
                dot_thread.join(timeout=0.1)
                print()  # New line after dots
        else:
            try:
                result = subprocess.run(
                    cmd, 
                    capture_output=True, 
                    text=True, 
                    timeout=test_file.timeout
                )
            except subprocess.TimeoutExpired:
                duration = time.time() - start_time
                print(f"   ⏰ TIMEOUT ({duration:.1f}s)")
                return TestResult(
                    name=test_file.display_name,
                    file_path=test_file.file_path,
                    success=False,
                    duration=duration,
                    output="",
                    error_output=f"Test timed out after {test_file.timeout}s",
                    timeout_occurred=True,
                    category=test_file.category,
                    speed=test_file.speed
                )
        
        duration = time.time() - start_time
        success = result.returncode == 0
        
        if success:
            print(f"   ✅ PASSED ({duration:.1f}s)")
        else:
            print(f"   ❌ FAILED ({duration:.1f}s)")
            if result.stderr:
                print(f"   Error: {result.stderr[:200]}...")
        
        return TestResult(
            name=test_file.display_name,
            file_path=test_file.file_path,
            success=success,
            duration=duration,
            output=result.stdout,
            error_output=result.stderr,
            timeout_occurred=False,
            category=test_file.category,
            speed=test_file.speed
        )
    
    def run_parallel_safe_tests(self, test_files: List[TestFile], max_workers: int = 3) -> List[TestResult]:
        """Run independent tests in parallel."""
        print(f"\n🏃‍♂️ Running {len(test_files)} tests in parallel (max {max_workers} workers)...")
        
        results = []
        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            future_to_test = {
                executor.submit(self.run_test_file, test_file): test_file 
                for test_file in test_files
            }
            
            for future in as_completed(future_to_test):
                test_file = future_to_test[future]
                try:
                    result = future.result()
                    results.append(result)
                except Exception as e:
                    print(f"❌ Exception in {test_file.display_name}: {e}")
                    results.append(TestResult(
                        name=test_file.display_name,
                        file_path=test_file.file_path,
                        success=False,
                        duration=0.0,
                        output="",
                        error_output=str(e),
                        category=test_file.category,
                        speed=test_file.speed
                    ))
        
        return results
    
    def run_sequential_tests(self, test_files: List[TestFile]) -> List[TestResult]:
        """Run tests sequentially (for dependent or resource-intensive tests)."""
        if test_files:
            print(f"\n🐌 Running {len(test_files)} tests sequentially...")
        
        results = []
        for i, test_file in enumerate(test_files, 1):
            print(f"\n📊 Sequential Progress: {i}/{len(test_files)}")
            result = self.run_test_file(test_file)
            results.append(result)
        
        return results
    
    def categorize_tests_for_execution(self, test_files: List[TestFile]) -> Tuple[List[TestFile], List[TestFile]]:
        """Separate tests into parallel-safe and sequential groups."""
        parallel_safe = []
        sequential = []
        
        for test_file in test_files:
            # Run unit tests and fast core tests in parallel
            if (test_file.category == TestCategory.UNIT or 
                (test_file.category == TestCategory.CORE and test_file.speed == TestSpeed.FAST)):
                parallel_safe.append(test_file)
            # Run slow, API, integration, and real tests sequentially
            else:
                sequential.append(test_file)
        
        return parallel_safe, sequential
    
    def filter_tests(self, categories: List[str] = None, speeds: List[str] = None, 
                    require_server: bool = None, require_api_key: bool = None) -> List[TestFile]:
        """Filter tests based on criteria."""
        filtered_tests = self.test_files.copy()
        
        if categories:
            category_enums = [TestCategory(cat) for cat in categories]
            filtered_tests = [t for t in filtered_tests if t.category in category_enums]
        
        if speeds:
            speed_enums = [TestSpeed(speed) for speed in speeds]
            filtered_tests = [t for t in filtered_tests if t.speed in speed_enums]
        
        if require_server is not None:
            filtered_tests = [t for t in filtered_tests if t.requires_server == require_server]
        
        if require_api_key is not None:
            filtered_tests = [t for t in filtered_tests if t.requires_api_key == require_api_key]
        
        return filtered_tests
    
    def print_comprehensive_summary(self):
        """Print detailed test execution summary with metrics."""
        total_duration = time.time() - self.start_time
        
        print("\n" + "="*80)
        print("🎯 COMPREHENSIVE TEST EXECUTION SUMMARY")
        print("="*80)
        
        # Overall statistics
        total_tests = len(self.results)
        passed_tests = sum(1 for r in self.results if r.success)
        failed_tests = total_tests - passed_tests
        success_rate = (passed_tests / total_tests * 100) if total_tests > 0 else 0
        
        print(f"📊 OVERALL RESULTS:")
        print(f"   Total Tests: {total_tests}")
        print(f"   Passed: {passed_tests} ✅")
        print(f"   Failed: {failed_tests} ❌")
        print(f"   Success Rate: {success_rate:.1f}%")
        print(f"   Total Duration: {total_duration:.1f}s")
        
        # Category breakdown
        category_stats = {}
        for result in self.results:
            cat = result.category.value if result.category else "unknown"
            if cat not in category_stats:
                category_stats[cat] = {"passed": 0, "failed": 0, "duration": 0}
            
            if result.success:
                category_stats[cat]["passed"] += 1
            else:
                category_stats[cat]["failed"] += 1
            category_stats[cat]["duration"] += result.duration
        
        print(f"\n📂 CATEGORY BREAKDOWN:")
        for category, stats in sorted(category_stats.items()):
            total_cat = stats["passed"] + stats["failed"]
            cat_success_rate = (stats["passed"] / total_cat * 100) if total_cat > 0 else 0
            print(f"   {category.upper():12} - {stats['passed']:2d}✅ {stats['failed']:2d}❌ "
                  f"({cat_success_rate:5.1f}%) {stats['duration']:6.1f}s")
        
        # Speed breakdown
        print(f"\n⚡ SPEED BREAKDOWN:")
        speed_stats = {}
        for result in self.results:
            speed = result.speed.value if result.speed else "unknown"
            if speed not in speed_stats:
                speed_stats[speed] = {"count": 0, "avg_duration": 0, "total_duration": 0}
            speed_stats[speed]["count"] += 1
            speed_stats[speed]["total_duration"] += result.duration
        
        for speed, stats in sorted(speed_stats.items()):
            avg_duration = stats["total_duration"] / stats["count"] if stats["count"] > 0 else 0
            print(f"   {speed.upper():12} - {stats['count']:2d} tests, avg {avg_duration:5.1f}s")
        
        # Performance summary
        print(f"\n⏱️  PERFORMANCE SUMMARY:")
        self.results.sort(key=lambda x: x.duration, reverse=True)
        print(f"   Slowest Tests:")
        for result in self.results[:5]:
            status = "✅" if result.success else "❌"
            print(f"      {status} {result.name:35} {result.duration:6.1f}s")
        
        # Failed tests detail
        if failed_tests > 0:
            print(f"\n❌ FAILED TESTS DETAIL:")
            for result in self.results:
                if not result.success:
                    print(f"   • {result.name}")
                    print(f"     File: {result.file_path}")
                    print(f"     Duration: {result.duration:.1f}s")
                    if result.timeout_occurred:
                        print(f"     Issue: TIMEOUT")
                    elif result.error_output:
                        # Show first line of error for context
                        error_lines = result.error_output.split('\n')
                        for line in error_lines[:2]:
                            if line.strip():
                                print(f"     Error: {line[:80]}...")
                                break
                    print()
        
        print("="*80)
        return failed_tests == 0
    
    def run_comprehensive_suite(self, categories: List[str] = None, speeds: List[str] = None,
                               require_server: bool = None, require_api_key: bool = None,
                               parallel_workers: int = 3) -> bool:
        """Run the comprehensive test suite with filtering options."""
        
        print("🚀 COMPREHENSIVE TEST RUNNER")
        print("="*80)
        
        # Filter tests based on criteria
        test_files = self.filter_tests(categories, speeds, require_server, require_api_key)
        
        if not test_files:
            print("❌ No tests match the specified criteria.")
            return False
        
        print(f"📋 Selected {len(test_files)} tests for execution")
        
        # Show test plan
        print(f"\n📑 TEST EXECUTION PLAN:")
        for category in TestCategory:
            cat_tests = [t for t in test_files if t.category == category]
            if cat_tests:
                print(f"   {category.value.upper():12} - {len(cat_tests)} tests")
        
        # Categorize for execution strategy
        parallel_tests, sequential_tests = self.categorize_tests_for_execution(test_files)
        
        print(f"\n🔄 EXECUTION STRATEGY:")
        print(f"   Parallel: {len(parallel_tests)} tests (unit + fast core)")
        print(f"   Sequential: {len(sequential_tests)} tests (slow + integration + api)")
        
        # Execute parallel tests
        if parallel_tests:
            parallel_results = self.run_parallel_safe_tests(parallel_tests, parallel_workers)
            self.results.extend(parallel_results)
        
        # Execute sequential tests
        if sequential_tests:
            sequential_results = self.run_sequential_tests(sequential_tests)
            self.results.extend(sequential_results)
        
        # Generate comprehensive summary
        return self.print_comprehensive_summary()


def main():
    """Main entry point with argument parsing."""
    parser = argparse.ArgumentParser(
        description="Comprehensive Test Runner with Enhanced Progress Feedback",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  # Run all tests
  python3 tests/run_comprehensive_tests.py
  
  # Run only unit tests
  python3 tests/run_comprehensive_tests.py --categories unit
  
  # Run fast tests only
  python3 tests/run_comprehensive_tests.py --speeds fast
  
  # Run tests that don't require server
  python3 tests/run_comprehensive_tests.py --no-server
  
  # Run core framework tests
  python3 tests/run_comprehensive_tests.py --categories core
  
  # Run with more parallel workers
  python3 tests/run_comprehensive_tests.py --workers 5
        """
    )
    
    parser.add_argument(
        '--categories', 
        nargs='+', 
        choices=['unit', 'core', 'integration', 'api', 'real', 'e2e'],
        help='Test categories to run'
    )
    parser.add_argument(
        '--speeds', 
        nargs='+', 
        choices=['fast', 'medium', 'slow', 'very_slow'],
        help='Test speeds to run'
    )
    parser.add_argument(
        '--no-server', 
        action='store_true',
        help='Exclude tests that require a running server'
    )
    parser.add_argument(
        '--no-api-key', 
        action='store_true',
        help='Exclude tests that require API keys'
    )
    parser.add_argument(
        '--workers', 
        type=int, 
        default=3,
        help='Number of parallel workers (default: 3)'
    )
    
    args = parser.parse_args()
    
    # Check if we're in the right directory
    if not Path('tests').exists():
        print("❌ Error: tests directory not found")
        print("   Please run from the agentflow root directory")
        sys.exit(1)
    
    # Create and run test suite
    runner = ComprehensiveTestRunner()
    
    success = runner.run_comprehensive_suite(
        categories=args.categories,
        speeds=args.speeds,
        require_server=False if args.no_server else None,
        require_api_key=False if args.no_api_key else None,
        parallel_workers=args.workers
    )
    
    sys.exit(0 if success else 1)


if __name__ == "__main__":
    main() 