#!/usr/bin/env python3
"""
Comprehensive Test Runner for AgentFlow
=======================================

This script runs all tests in the proper categories:
- Unit tests (fast, isolated)
- Integration tests (component interactions)  
- E2E tests (full workflows, including real services)

Usage:
    python tests/run_all_tests.py [--unit] [--integration] [--e2e] [--real-services]
    
Options:
    --unit          Run only unit tests
    --integration   Run only integration tests  
    --e2e           Run only e2e tests
    --real-services Run real service tests (requires OpenAI API key)
    --pytest        Use pytest instead of direct execution
    
Examples:
    python tests/run_all_tests.py --unit
    python tests/run_all_tests.py --integration --e2e
    python tests/run_all_tests.py --real-services
"""

import asyncio
import sys
import argparse
import subprocess
from pathlib import Path
from typing import List, Dict, Any

# Add the project root to the Python path
project_root = Path(__file__).parent.parent
sys.path.insert(0, str(project_root))

def run_pytest_suite(test_path: str, description: str) -> Dict[str, Any]:
    """Run a pytest suite and return results."""
    print(f"\n{'='*60}")
    print(f"🧪 {description.upper()}")
    print(f"{'='*60}")
    
    try:
        result = subprocess.run([
            sys.executable, "-m", "pytest", 
            test_path, 
            "-v", 
            "--tb=short"
        ], 
        cwd=project_root,
        env={**dict(os.environ), "PYTHONPATH": str(project_root)},
        capture_output=True, 
        text=True
        )
        
        print(result.stdout)
        if result.stderr:
            print("STDERR:", result.stderr)
            
        return {
            "success": result.returncode == 0,
            "returncode": result.returncode,
            "stdout": result.stdout,
            "stderr": result.stderr
        }
    except Exception as e:
        print(f"❌ Error running {description}: {e}")
        return {"success": False, "error": str(e)}

def run_direct_test(test_file: Path, description: str) -> Dict[str, Any]:
    """Run a test file directly and return results."""
    print(f"\n{'='*60}")
    print(f"🧪 {description.upper()}")
    print(f"{'='*60}")
    
    try:
        result = subprocess.run([
            sys.executable, str(test_file)
        ], 
        cwd=project_root,
        env={**dict(os.environ), "PYTHONPATH": str(project_root)},
        capture_output=True, 
        text=True
        )
        
        print(result.stdout)
        if result.stderr:
            print("STDERR:", result.stderr)
            
        return {
            "success": result.returncode == 0,
            "returncode": result.returncode,
            "stdout": result.stdout,
            "stderr": result.stderr
        }
    except Exception as e:
        print(f"❌ Error running {description}: {e}")
        return {"success": False, "error": str(e)}

def main():
    """Main test runner."""
    parser = argparse.ArgumentParser(description="Run AgentFlow test suites")
    parser.add_argument("--unit", action="store_true", help="Run unit tests")
    parser.add_argument("--integration", action="store_true", help="Run integration tests")
    parser.add_argument("--e2e", action="store_true", help="Run e2e tests")
    parser.add_argument("--real-services", action="store_true", help="Run real service tests")
    parser.add_argument("--pytest", action="store_true", help="Use pytest runner")
    
    args = parser.parse_args()
    
    # If no specific tests requested, run all except real services
    if not any([args.unit, args.integration, args.e2e, args.real_services]):
        args.unit = True
        args.integration = True
        args.e2e = True
    
    results = []
    
    print("🚀 AGENTFLOW COMPREHENSIVE TEST SUITE")
    print("=" * 60)
    
    # Unit Tests
    if args.unit:
        if args.pytest:
            result = run_pytest_suite("tests/unit/", "Unit Tests (pytest)")
        else:
            # Run comprehensive unit tests directly
            unit_tests = [
                ("tests/unit/test_agent_creation_comprehensive.py", "Agent Creation Tests"),
                ("tests/unit/test_tool_creation_comprehensive.py", "Tool Creation Tests"),
                ("tests/unit/test_llm_services_comprehensive.py", "LLM Services Tests"),
            ]
            
            for test_file, description in unit_tests:
                test_path = project_root / test_file
                if test_path.exists():
                    result = run_direct_test(test_path, description)
                    results.append((description, result))
    
    # Integration Tests  
    if args.integration:
        if args.pytest:
            result = run_pytest_suite("tests/integration/", "Integration Tests (pytest)")
        else:
            # Run comprehensive integration tests directly
            integration_tests = [
                ("tests/integration/test_mock_services.py", "Mock Service Integration"),
                ("tests/integration/test_integration_flows_comprehensive.py", "Integration Flows"),
                ("tests/integration/test_streaming_system_comprehensive.py", "Streaming System"),
                ("tests/integration/test_tool_execution_comprehensive.py", "Tool Execution"),
                ("tests/integration/test_knowledge_system_comprehensive.py", "Knowledge System"),
                ("tests/integration/test_internal_tools_comprehensive.py", "Internal Tools"),
            ]
            
            for test_file, description in integration_tests:
                test_path = project_root / test_file
                if test_path.exists():
                    result = run_direct_test(test_path, description)
                    results.append((description, result))
    
    # E2E Tests
    if args.e2e:
        if args.pytest:
            result = run_pytest_suite("tests/e2e/", "E2E Tests (pytest)")
        else:
            # Run comprehensive e2e tests directly
            e2e_tests = [
                ("tests/e2e/test_agent_execution_comprehensive.py", "Agent Execution E2E"),
            ]
            
            for test_file, description in e2e_tests:
                test_path = project_root / test_file
                if test_path.exists():
                    result = run_direct_test(test_path, description)
                    results.append((description, result))
    
    # Real Service Tests (requires API key)
    if args.real_services:
        print("\n⚠️  REAL SERVICE TESTS - These make actual API calls!")
        print("   Ensure you have OPENAI_API_KEY set in your .env file")
        
        real_service_tests = [
            ("tests/e2e/test_real_services.py", "Real OpenAI Service Integration"),
        ]
        
        for test_file, description in real_service_tests:
            test_path = project_root / test_file
            if test_path.exists():
                result = run_direct_test(test_path, description)
                results.append((description, result))
    
    # Summary
    print(f"\n{'='*60}")
    print("📊 TEST SUMMARY")
    print(f"{'='*60}")
    
    total_tests = len(results)
    passed_tests = sum(1 for _, result in results if result.get("success", False))
    failed_tests = total_tests - passed_tests
    
    print(f"Total Test Suites: {total_tests}")
    print(f"✅ Passed: {passed_tests}")
    print(f"❌ Failed: {failed_tests}")
    
    if failed_tests > 0:
        print(f"\n❌ Failed Test Suites:")
        for description, result in results:
            if not result.get("success", False):
                print(f"  • {description}")
    
    # Exit with appropriate code
    sys.exit(0 if failed_tests == 0 else 1)

if __name__ == "__main__":
    import os
    main() 