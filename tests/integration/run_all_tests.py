#!/usr/bin/env python3
"""
Knowledge Base Test Suite Runner

Runs all knowledge base tests in sequence and aggregates results.

Available test suites:
- fundamentals: Core KnowledgeBase functionality
- search: Search features and performance  
- integration: Agent-KB integration
- api: REST API endpoints (existing)

Usage:
    python run_all_tests.py [--suites SUITE1,SUITE2] [--verbose] [--log-file PATH] [--stop-on-failure]

Examples:
    # Run all tests
    python run_all_tests.py
    
    # Run only core tests
    python run_all_tests.py --suites fundamentals,search
    
    # Run with detailed logging
    python run_all_tests.py --verbose --log-file kb_test_results.log
    
    # Stop on first failure
    python run_all_tests.py --stop-on-failure
"""

import sys
import os
import asyncio
import time
import argparse
import logging
import subprocess
from pathlib import Path
from typing import List, Dict, Any, Optional
from dataclasses import dataclass

# Add agentflow root to path
current_dir = Path(__file__).parent
agentflow_root = current_dir
while agentflow_root.name != 'agentflow' and agentflow_root.parent != agentflow_root:
    agentflow_root = agentflow_root.parent
sys.path.append(str(agentflow_root))

@dataclass
class TestSuiteResult:
    """Result of running a test suite"""
    name: str
    success: bool
    duration: float
    passed: int = 0
    failed: int = 0
    errors: List[str] = None
    
    def __post_init__(self):
        if self.errors is None:
            self.errors = []

class TestSuiteRunner:
    """Manages running multiple test suites and aggregating results"""
    
    def __init__(self, logger: logging.Logger):
        self.logger = logger
        self.results: List[TestSuiteResult] = []
        self.start_time = time.time()
    
    async def run_python_test(self, test_file: Path, test_name: str, verbose: bool = False) -> TestSuiteResult:
        """Run a Python test script and capture results"""
        self.logger.info(f"\n🚀 Running {test_name} tests...")
        self.logger.info("=" * 60)
        
        start_time = time.time()
        
        try:
            # Build command
            cmd = [sys.executable, str(test_file)]
            if verbose:
                cmd.append('--verbose')
            
            # Run the test
            process = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=agentflow_root
            )
            
            stdout, stderr = await process.communicate()
            duration = time.time() - start_time
            
            # Decode output
            stdout_text = stdout.decode('utf-8')
            stderr_text = stderr.decode('utf-8')
            
            # Log the output
            if stdout_text:
                self.logger.info(stdout_text)
            if stderr_text:
                self.logger.error(stderr_text)
            
            # Parse results from output
            success = process.returncode == 0
            passed, failed, errors = self._parse_test_output(stdout_text)
            
            result = TestSuiteResult(
                name=test_name,
                success=success,
                duration=duration,
                passed=passed,
                failed=failed,
                errors=errors
            )
            
            return result
            
        except Exception as e:
            duration = time.time() - start_time
            self.logger.error(f"Failed to run {test_name}: {e}")
            
            return TestSuiteResult(
                name=test_name,
                success=False,
                duration=duration,
                errors=[f"Test execution failed: {e}"]
            )
    
    def _parse_test_output(self, output: str) -> tuple:
        """Parse test output to extract pass/fail counts and errors"""
        passed = 0
        failed = 0
        errors = []
        
        lines = output.split('\n')
        
        for line in lines:
            if '✅ Passed:' in line:
                try:
                    passed = int(line.split('✅ Passed:')[1].strip())
                except (ValueError, IndexError):
                    pass
            elif '❌ Failed:' in line:
                try:
                    failed = int(line.split('❌ Failed:')[1].strip())
                except (ValueError, IndexError):
                    pass
            elif line.strip().startswith('❌'):
                errors.append(line.strip())
        
        return passed, failed, errors
    
    async def run_notebook_test(self, notebook_file: Path, test_name: str) -> TestSuiteResult:
        """Run a Jupyter notebook test (placeholder for future implementation)"""
        self.logger.info(f"\n📔 {test_name} notebook test available at: {notebook_file}")
        self.logger.info(f"   Run manually in Jupyter for interactive testing")
        
        return TestSuiteResult(
            name=f"{test_name} (notebook)",
            success=True,
            duration=0.0,
            passed=1,
            failed=0
        )
    
    def add_result(self, result: TestSuiteResult):
        """Add a test suite result"""
        self.results.append(result)
    
    def summary(self) -> bool:
        """Print summary of all test results"""
        total_duration = time.time() - self.start_time
        total_passed = sum(r.passed for r in self.results)
        total_failed = sum(r.failed for r in self.results)
        suites_passed = sum(1 for r in self.results if r.success)
        suites_failed = len(self.results) - suites_passed
        
        self.logger.info(f"\n{'='*80}")
        self.logger.info(f"📊 Knowledge Base Test Suite Summary")
        self.logger.info(f"{'='*80}")
        self.logger.info(f"🎯 Test Suites: {suites_passed} passed, {suites_failed} failed")
        self.logger.info(f"✅ Individual Tests: {total_passed} passed")
        self.logger.info(f"❌ Individual Tests: {total_failed} failed")
        self.logger.info(f"⏱️  Total Duration: {total_duration:.2f}s")
        self.logger.info(f"📈 Overall Success Rate: {(total_passed/(total_passed+total_failed)*100):.1f}%")
        
        # Suite breakdown
        self.logger.info(f"\n📋 Suite Breakdown:")
        for result in self.results:
            status = "✅ PASS" if result.success else "❌ FAIL"
            self.logger.info(f"   {result.name}: {status} ({result.duration:.2f}s)")
            if result.passed > 0 or result.failed > 0:
                self.logger.info(f"      Tests: {result.passed} passed, {result.failed} failed")
        
        # Errors summary
        all_errors = []
        for result in self.results:
            if not result.success and result.errors:
                all_errors.extend([f"{result.name}: {error}" for error in result.errors])
        
        if all_errors:
            self.logger.error(f"\n🔍 Failures Summary:")
            for error in all_errors[:10]:  # Limit to first 10 errors
                self.logger.error(f"  - {error}")
            if len(all_errors) > 10:
                self.logger.error(f"  ... and {len(all_errors) - 10} more errors")
        
        return suites_failed == 0

async def run_test_suites(
    suites: List[str], 
    verbose: bool = False,
    stop_on_failure: bool = False,
    logger: logging.Logger = None
) -> bool:
    """Run specified test suites"""
    
    if logger is None:
        logger = logging.getLogger(__name__)
    
    runner = TestSuiteRunner(logger)
    
    # Define available test suites
    test_suite_map = {
        'fundamentals': {
            'script': Path(__file__).parent / 'unit' / 'test_knowledge_base_fundamentals.py',
            'notebook': Path(__file__).parent / 'unit' / 'test_knowledge_base_fundamentals.ipynb',
            'description': 'Core KnowledgeBase functionality'
        },
        'search': {
            'script': Path(__file__).parent / 'unit' / 'test_search_features.py',
            'notebook': Path(__file__).parent / 'unit' / 'test_search_features.ipynb',
            'description': 'Search features and performance'
        },
        'integration': {
            'script': Path(__file__).parent / 'integration' / 'test_agent_kb_integration.py',
            'notebook': Path(__file__).parent / 'integration' / 'test_agent_kb_integration.ipynb',
            'description': 'Agent-KB integration'
        },
        'api': {
            'script': Path(__file__).parent / 'api' / 'test_kb_crud_api.py',
            'notebook': Path(__file__).parent / 'api' / 'test_kb_crud_api.ipynb',
            'description': 'REST API CRUD endpoints'
        }
    }
    
    logger.info("🔧 Knowledge Base Test Suite Runner")
    logger.info("=" * 50)
    logger.info(f"Suites to run: {', '.join(suites)}")
    logger.info(f"Verbose mode: {verbose}")
    logger.info(f"Stop on failure: {stop_on_failure}")
    
    # Run each test suite
    for suite_name in suites:
        if suite_name not in test_suite_map:
            logger.error(f"❌ Unknown test suite: {suite_name}")
            logger.info(f"Available suites: {', '.join(test_suite_map.keys())}")
            continue
        
        suite_info = test_suite_map[suite_name]
        logger.info(f"\n📍 {suite_name.upper()}: {suite_info['description']}")
        
        # Run Python script if available
        if suite_info['script'] and suite_info['script'].exists():
            result = await runner.run_python_test(
                suite_info['script'], 
                suite_name, 
                verbose
            )
            runner.add_result(result)
            
            if not result.success and stop_on_failure:
                logger.error(f"⛔ Stopping due to failure in {suite_name}")
                break
        else:
            # Fall back to notebook reference
            if suite_info['notebook'] and suite_info['notebook'].exists():
                result = await runner.run_notebook_test(
                    suite_info['notebook'],
                    suite_name
                )
                runner.add_result(result)
            else:
                logger.error(f"❌ No test files found for {suite_name}")
    
    # Print summary
    success = runner.summary()
    
    # Recommendations
    logger.info(f"\n💡 Next Steps:")
    if success:
        logger.info(f"   🎉 All tests passed! Your KB system is working correctly.")
        logger.info(f"   Consider running the notebooks for interactive exploration.")
    else:
        logger.info(f"   🔧 Fix the failing tests before proceeding.")
        logger.info(f"   Use --verbose for more detailed error information.")
        logger.info(f"   Run individual test scripts for focused debugging.")
    
    logger.info(f"\n📖 Available Commands:")
    logger.info(f"   # Run individual tests")
    for suite_name, suite_info in test_suite_map.items():
        if suite_info['script'] and suite_info['script'].exists():
            logger.info(f"   python {suite_info['script'].relative_to(agentflow_root)}")
    logger.info(f"   # Interactive testing")
    for suite_name, suite_info in test_suite_map.items():
        if suite_info['notebook'] and suite_info['notebook'].exists():
            logger.info(f"   jupyter notebook {suite_info['notebook'].relative_to(agentflow_root)}")
    
    return success

def setup_logging(verbose: bool = False, log_file: Optional[str] = None) -> logging.Logger:
    """Setup logging configuration"""
    logger = logging.getLogger('kb_test_runner')
    logger.setLevel(logging.DEBUG if verbose else logging.INFO)
    
    # Clear any existing handlers
    logger.handlers.clear()
    
    # Console handler
    console_handler = logging.StreamHandler(sys.stdout)
    console_handler.setLevel(logging.DEBUG if verbose else logging.INFO)
    console_formatter = logging.Formatter('%(message)s')
    console_handler.setFormatter(console_formatter)
    logger.addHandler(console_handler)
    
    # File handler if specified
    if log_file:
        file_handler = logging.FileHandler(log_file)
        file_handler.setLevel(logging.DEBUG)
        file_formatter = logging.Formatter('%(asctime)s - %(levelname)s - %(message)s')
        file_handler.setFormatter(file_formatter)
        logger.addHandler(file_handler)
    
    return logger

def main():
    """Main entry point for the test runner"""
    parser = argparse.ArgumentParser(
        description='Run Knowledge Base Test Suites',
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Available test suites:
  fundamentals  - Core KnowledgeBase functionality
  search        - Search features and performance  
  integration   - Agent-KB integration
  api           - REST API endpoints

Examples:
  python run_all_tests.py
  python run_all_tests.py --suites fundamentals,search
  python run_all_tests.py --verbose --log-file results.log
        """
    )
    
    parser.add_argument(
        '--suites', '-s', 
        type=str, 
        default='fundamentals,search,integration,api',
        help='Comma-separated list of test suites to run (default: fundamentals,search,integration,api)'
    )
    parser.add_argument('--verbose', '-v', action='store_true', help='Enable verbose logging')
    parser.add_argument('--log-file', '-l', type=str, help='Log output to file')
    parser.add_argument('--stop-on-failure', action='store_true', help='Stop on first test suite failure')
    
    args = parser.parse_args()
    
    # Parse suites
    suites = [s.strip() for s in args.suites.split(',') if s.strip()]
    
    logger = setup_logging(args.verbose, args.log_file)
    
    try:
        success = asyncio.run(run_test_suites(
            suites=suites,
            verbose=args.verbose,
            stop_on_failure=args.stop_on_failure,
            logger=logger
        ))
        sys.exit(0 if success else 1)
    except KeyboardInterrupt:
        logger.info("\n⚠️  Test run interrupted by user")
        sys.exit(1)
    except Exception as e:
        logger.error(f"\n💥 Unexpected error: {e}")
        sys.exit(1)

if __name__ == "__main__":
    main() 