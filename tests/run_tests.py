#!/usr/bin/env python3
"""
AgentFlow Test Runner

Centralized test runner for the AgentFlow framework test suite.
Supports running different test categories with appropriate configurations.
"""

import argparse
import sys
import subprocess
import time
from pathlib import Path

def run_command(cmd, description=""):
    """Run a command and return success status."""
    print(f"\n🚀 Running: {description}")
    print(f"Command: {' '.join(cmd)}")
    print("=" * 60)
    
    start_time = time.time()
    try:
        result = subprocess.run(cmd, check=True, capture_output=False)
        duration = time.time() - start_time
        print(f"✅ {description} - PASSED ({duration:.1f}s)")
        return True
    except subprocess.CalledProcessError as e:
        duration = time.time() - start_time
        print(f"❌ {description} - FAILED ({duration:.1f}s)")
        print(f"Exit code: {e.returncode}")
        return False

def main():
    parser = argparse.ArgumentParser(description="AgentFlow Test Runner")
    
    # Test category options
    parser.add_argument("--production", action="store_true", 
                       help="Run production readiness tests")
    parser.add_argument("--integration", action="store_true",
                       help="Run integration tests (both mock and OpenAI)")
    parser.add_argument("--mock", action="store_true",
                       help="Run mock integration tests only")
    parser.add_argument("--openai", action="store_true", 
                       help="Run OpenAI integration tests only")
    parser.add_argument("--validation", action="store_true",
                       help="Run comprehensive validation suite")
    parser.add_argument("--api", action="store_true",
                       help="Run API endpoint tests")
    parser.add_argument("--core", action="store_true",
                       help="Run core framework tests")
    parser.add_argument("--all", action="store_true",
                       help="Run all tests")
    
    # Options
    parser.add_argument("--verbose", action="store_true",
                       help="Show verbose output")
    parser.add_argument("--fast", action="store_true",
                       help="Run only fast tests (skip slow validation)")
    
    args = parser.parse_args()
    
    # Default to production readiness if no specific category selected
    if not any([args.production, args.integration, args.mock, args.openai, 
                args.validation, args.api, args.core, args.all]):
        args.production = True
    
    print("🧪 AgentFlow Test Runner")
    print("=" * 60)
    
    # Change to tests directory
    tests_dir = Path(__file__).parent
    original_dir = Path.cwd()
    
    try:
        # Change to agentflow directory (parent of tests)
        agentflow_dir = tests_dir.parent
        import os
        os.chdir(agentflow_dir)
        
        success_count = 0
        total_count = 0
        
        # Production readiness tests
        if args.production or args.all:
            total_count += 1
            if run_command(["python3", "tests/test_production_readiness.py"], 
                          "Production Readiness Tests"):
                success_count += 1
        
        # Integration tests
        if args.integration or args.all:
            if args.mock or args.integration or args.all:
                total_count += 1
                if run_command(["python3", "tests/test_integration_mock.py"],
                              "Mock Integration Tests"):
                    success_count += 1
            
            if args.openai or args.integration or args.all:
                total_count += 1
                if run_command(["python3", "tests/test_integration_openai.py"],
                              "OpenAI Integration Tests"):
                    success_count += 1
        
        # Mock tests only
        if args.mock and not args.integration:
            total_count += 1
            if run_command(["python3", "tests/test_integration_mock.py"],
                          "Mock Integration Tests"):
                success_count += 1
        
        # OpenAI tests only  
        if args.openai and not args.integration:
            total_count += 1
            if run_command(["python3", "tests/test_integration_openai.py"],
                          "OpenAI Integration Tests"):
                success_count += 1
        
        # Validation suite
        if args.validation or (args.all and not args.fast):
            total_count += 1
            if run_command(["python3", "tests/test_validation_suite.py"],
                          "Comprehensive Validation Suite"):
                success_count += 1
        
        # API tests
        if args.api or args.all:
            total_count += 1
            if run_command(["python3", "-m", "pytest", "tests/api/", "-v"],
                          "API Endpoint Tests"):
                success_count += 1
        
        # Core tests
        if args.core or args.all:
            total_count += 1
            if run_command(["python3", "-m", "pytest", "tests/core/", "-v"],
                          "Core Framework Tests"):
                success_count += 1
        
        # Summary
        print("\n" + "=" * 60)
        print("🧪 TEST SUMMARY")
        print("=" * 60)
        print(f"📊 Results:")
        print(f"   Total Test Categories: {total_count}")
        print(f"   Passed: {success_count}")
        print(f"   Failed: {total_count - success_count}")
        print(f"   Success Rate: {(success_count/total_count)*100:.1f}%")
        
        if success_count == total_count:
            print("\n🎉 ALL TESTS PASSED!")
            print("   AgentFlow is ready for use")
            return 0
        else:
            print(f"\n❌ {total_count - success_count} TEST CATEGORIES FAILED")
            print("   Please review the failed tests above")
            return 1
            
    finally:
        # Restore original directory
        os.chdir(original_dir)

if __name__ == "__main__":
    sys.exit(main()) 