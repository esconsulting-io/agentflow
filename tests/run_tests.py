#!/usr/bin/env python3
"""
AgentFlow Centralized Test Runner

Runs all tests in the organized test structure:
- API tests (requires server)
- Core tests (framework functionality) 
- Examples (end-to-end walkthroughs)

Usage:
    python tests/run_tests.py [--api] [--core] [--examples] [--all]
    
Options:
    --api          Run API endpoint tests only
    --core         Run core framework tests only
    --examples     Run example walkthroughs only
    --all          Run all test categories (default)
    --verbose      Show detailed output
    --help         Show this help message
    
Examples:
    python tests/run_tests.py --api
    python tests/run_tests.py --core --verbose
    python tests/run_tests.py --all
"""

import sys
import os
import subprocess
import argparse
import time
from pathlib import Path
from typing import List, Dict, Any, Optional

# Add agentflow root to path
current_dir = Path(__file__).parent
agentflow_root = current_dir.parent
sys.path.insert(0, str(agentflow_root))

class TestRunner:
    """Centralized test runner for AgentFlow"""
    
    def __init__(self, verbose: bool = False):
        self.verbose = verbose
        self.passed = 0
        self.failed = 0
        self.test_results: List[Dict[str, Any]] = []
        
    def run_test_script(self, script_path: Path, description: str) -> bool:
        """Run a single test script and return success status"""
        if not script_path.exists():
            print(f"   ❌ {description}: Script not found at {script_path}")
            return False
            
        print(f"🧪 Running: {description}")
        if self.verbose:
            print(f"   📁 Script: {script_path}")
        
        start_time = time.time()
        
        try:
            # Run the test script
            result = subprocess.run(
                [sys.executable, str(script_path)],
                cwd=str(agentflow_root),
                capture_output=not self.verbose,  # Show output if verbose
                text=True,
                timeout=300  # 5 minute timeout
            )
            
            duration = time.time() - start_time
            
            if result.returncode == 0:
                print(f"   ✅ {description}: PASSED ({duration:.1f}s)")
                self.test_results.append({
                    "name": description,
                    "status": "passed",
                    "duration": duration,
                    "output": result.stdout if not self.verbose else ""
                })
                return True
            else:
                print(f"   ❌ {description}: FAILED ({duration:.1f}s)")
                if result.stderr and not self.verbose:
                    print(f"      Error: {result.stderr.strip()}")
                self.test_results.append({
                    "name": description,
                    "status": "failed", 
                    "duration": duration,
                    "error": result.stderr,
                    "output": result.stdout
                })
                return False
                
        except subprocess.TimeoutExpired:
            print(f"   ⏰ {description}: TIMEOUT (>5 minutes)")
            self.test_results.append({
                "name": description,
                "status": "timeout",
                "duration": 300,
                "error": "Test timed out after 5 minutes"
            })
            return False
        except Exception as e:
            print(f"   💥 {description}: ERROR - {e}")
            self.test_results.append({
                "name": description,
                "status": "error",
                "duration": 0,
                "error": str(e)
            })
            return False
    
    def check_server_running(self) -> bool:
        """Check if the backend server is running"""
        try:
            import requests
            response = requests.get("http://localhost:8000/", timeout=5)
            return response.status_code == 200
        except:
            return False
    
    def run_api_tests(self) -> bool:
        """Run API endpoint tests"""
        print("\n🌐 API ENDPOINT TESTS")
        print("=" * 50)
        
        # Check if server is running
        if not self.check_server_running():
            print("⚠️  Backend server not running!")
            print("   Start server with: python3 -m uvicorn main:app --host 0.0.0.0 --port 8000 --reload")
            print("   Skipping API tests...")
            return False
        
        print("✅ Backend server is running")
        
        api_tests = [
            (current_dir / "api" / "test_config_endpoints.py", "Configuration Endpoints"),
            (current_dir / "api" / "test_api_comprehensive.py", "Comprehensive API Endpoints")
        ]
        
        passed = 0
        total = len(api_tests)
        
        for script_path, description in api_tests:
            if self.run_test_script(script_path, description):
                passed += 1
        
        success = passed == total
        print(f"\n📊 API Tests Summary: {passed}/{total} passed")
        return success
    
    def run_core_tests(self) -> bool:
        """Run core framework tests"""
        print("\n🔧 CORE FRAMEWORK TESTS")
        print("=" * 50)
        
        core_tests = [
            (current_dir / "core" / "test_knowledge_base_fundamentals.py", "Knowledge Base Fundamentals"),
            (current_dir / "core" / "test_search_features.py", "Knowledge Base Search Features")
        ]
        
        passed = 0
        total = len(core_tests)
        
        for script_path, description in core_tests:
            if script_path.exists():
                if self.run_test_script(script_path, description):
                    passed += 1
            else:
                print(f"   ⚠️  {description}: Script not found at {script_path}")
                total -= 1
        
        success = passed == total if total > 0 else True
        print(f"\n📊 Core Tests Summary: {passed}/{total} passed")
        return success
    
    def run_examples(self) -> bool:
        """Run example walkthroughs"""
        print("\n📚 EXAMPLE WALKTHROUGHS")
        print("=" * 50)
        
        # Look in both tests/examples and examples directories
        example_tests = [
            (current_dir / "examples" / "agent_walkthrough_mock.py", "Mock Service Walkthrough"),
            (current_dir / "examples" / "agent_walkthrough_real.py", "Real Service Walkthrough"),
            (agentflow_root / "examples" / "agent_walkthrough_mock.py", "Mock Service Walkthrough (Original)"),
            (agentflow_root / "examples" / "agent_walkthrough_real.py", "Real Service Walkthrough (Original)")
        ]
        
        passed = 0
        total = 0
        
        for script_path, description in example_tests:
            if script_path.exists():
                total += 1
                if self.run_test_script(script_path, description):
                    passed += 1
        
        if total == 0:
            print("   ⚠️  No example walkthrough scripts found")
            return True
        
        success = passed == total
        print(f"\n📊 Examples Summary: {passed}/{total} passed")
        return success
    
    def show_summary(self) -> bool:
        """Show overall test summary"""
        total_tests = len(self.test_results)
        passed_tests = sum(1 for result in self.test_results if result["status"] == "passed")
        failed_tests = total_tests - passed_tests
        
        print(f"\n{'='*70}")
        print("📊 OVERALL TEST SUMMARY")
        print(f"{'='*70}")
        
        print(f"Total Tests: {total_tests}")
        print(f"✅ Passed: {passed_tests}")
        print(f"❌ Failed: {failed_tests}")
        
        if failed_tests > 0:
            print(f"\n❌ Failed Tests:")
            for result in self.test_results:
                if result["status"] != "passed":
                    print(f"  • {result['name']} ({result['status']})")
                    if result.get('error'):
                        print(f"    Error: {result['error']}")
        
        total_duration = sum(result.get("duration", 0) for result in self.test_results)
        print(f"\n⏱️  Total Duration: {total_duration:.1f}s")
        print(f"📈 Success Rate: {(passed_tests/total_tests*100):.1f}%" if total_tests > 0 else "📈 Success Rate: 0.0%")
        
        return failed_tests == 0

def main():
    """Main test runner function"""
    parser = argparse.ArgumentParser(
        description="AgentFlow Centralized Test Runner",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  python tests/run_tests.py --api
  python tests/run_tests.py --core --verbose  
  python tests/run_tests.py --all
        """
    )
    
    parser.add_argument("--api", action="store_true", help="Run API endpoint tests only")
    parser.add_argument("--core", action="store_true", help="Run core framework tests only")
    parser.add_argument("--examples", action="store_true", help="Run example walkthroughs only")
    parser.add_argument("--all", action="store_true", help="Run all test categories")
    parser.add_argument("--verbose", "-v", action="store_true", help="Show detailed output")
    
    args = parser.parse_args()
    
    # If no specific category is requested, run all
    if not any([args.api, args.core, args.examples, args.all]):
        args.all = True
    
    runner = TestRunner(verbose=args.verbose)
    
    print("🚀 AGENTFLOW TEST SUITE")
    print("=" * 70)
    print("🎯 Organized testing for maximum reliability")
    print()
    
    success = True
    
    if args.api or args.all:
        if not runner.run_api_tests():
            success = False
    
    if args.core or args.all:
        if not runner.run_core_tests():
            success = False
    
    if args.examples or args.all:
        if not runner.run_examples():
            success = False
    
    if not runner.show_summary():
        success = False
    
    if success:
        print("\n🎉 ALL TESTS PASSED! Your AgentFlow framework is working correctly.")
    else:
        print("\n💥 Some tests failed. Please review the errors above.")
    
    sys.exit(0 if success else 1)

if __name__ == "__main__":
    main() 