#!/usr/bin/env python3
"""
Master Test Runner
==================

Runs all test suites and provides comprehensive reporting.
"""

import asyncio
import subprocess
import sys
import os
from datetime import datetime
from pathlib import Path

def print_header(title: str):
    """Print a formatted header."""
    print(f"\n{'='*60}")
    print(f"🚀 {title}")
    print('='*60)

def print_section(title: str):
    """Print a formatted section header."""
    print(f"\n{'='*50}")
    print(f"📋 {title}")
    print('='*50)

def run_test_file(test_file: str) -> tuple[bool, str]:
    """Run a single test file and return success status and output."""
    print_section(f"Running {test_file}")
    
    try:
        # Run the test file
        result = subprocess.run(
            [sys.executable, test_file],
            capture_output=True,
            text=True,
            timeout=300  # 5 minute timeout
        )
        
        # Print the output
        print(result.stdout)
        if result.stderr:
            print("STDERR:", result.stderr)
        
        success = result.returncode == 0
        return success, result.stdout + result.stderr
        
    except subprocess.TimeoutExpired:
        error_msg = f"❌ {test_file} timed out after 5 minutes"
        print(error_msg)
        return False, error_msg
    except Exception as e:
        error_msg = f"❌ Failed to run {test_file}: {e}"
        print(error_msg)
        return False, error_msg

def main():
    """Run all test suites."""
    print_header("AGENTFLOW COMPREHENSIVE TEST SUITE")
    print("Running all test suites with real services...")
    
    # List of all test files
    test_files = [
        "test_agent_creation.py",
        "test_tool_creation.py", 
        "test_tool_execution.py",
        "test_agent_execution.py",
        "test_integration_flows.py",
        "test_mock_services.py",
        "test_real_services.py",
        "test_streaming_system.py",
        "test_knowledge_system.py",
        "test_llm_services.py",
        "test_internal_tools.py"
    ]
    
    # Track results
    results = {}
    total_tests = 0
    total_passed = 0
    total_failed = 0
    
    # Run each test file
    for test_file in test_files:
        if os.path.exists(test_file):
            success, output = run_test_file(test_file)
            results[test_file] = {
                'success': success,
                'output': output
            }
            
            # Extract test counts from output if available
            if "Passed:" in output and "Failed:" in output:
                try:
                    # Parse the test results
                    lines = output.split('\n')
                    for line in lines:
                        if "Passed:" in line and "Failed:" in line:
                            # Extract numbers from format: "✅ Passed: 14/14 (100.0%)"
                            parts = line.split()
                            for i, part in enumerate(parts):
                                if "Passed:" in part and i+1 < len(parts):
                                    passed_part = parts[i+1]  # "14/14"
                                    if "/" in passed_part:
                                        passed = int(passed_part.split('/')[0])
                                        total_passed += passed
                                        total_tests += int(passed_part.split('/')[1])
                                        break
                            for i, part in enumerate(parts):
                                if "Failed:" in part and i+1 < len(parts):
                                    failed_part = parts[i+1]  # "0/14"
                                    if "/" in failed_part:
                                        failed = int(failed_part.split('/')[0])
                                        total_failed += failed
                                        break
                            break
                except:
                    pass  # If parsing fails, continue
        else:
            print(f"⚠️  Test file {test_file} not found, skipping...")
    
    # Print comprehensive summary
    print_header("COMPREHENSIVE TEST RESULTS")
    
    print(f"📊 OVERALL STATISTICS")
    print(f"Total Test Files: {len([f for f in test_files if os.path.exists(f)])}")
    print(f"Total Individual Tests: {total_tests}")
    print(f"✅ Total Passed: {total_passed}")
    print(f"❌ Total Failed: {total_failed}")
    
    if total_tests > 0:
        pass_rate = (total_passed / total_tests) * 100
        print(f"📈 Overall Pass Rate: {pass_rate:.1f}%")
    
    # Print results by test file
    print_section("RESULTS BY TEST FILE")
    
    successful_files = 0
    failed_files = 0
    
    for test_file, result in results.items():
        if result['success']:
            print(f"✅ {test_file}: PASSED")
            successful_files += 1
        else:
            print(f"❌ {test_file}: FAILED")
            failed_files += 1
    
    print(f"\n📋 Test File Summary:")
    print(f"✅ Successful Files: {successful_files}")
    print(f"❌ Failed Files: {failed_files}")
    
    # Print failed test details
    if failed_files > 0:
        print_section("FAILED TEST DETAILS")
        for test_file, result in results.items():
            if not result['success']:
                print(f"\n❌ {test_file}:")
                print(result['output'][-500:])  # Show last 500 chars
    
    # Save detailed results to file
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    results_file = f"test_results_{timestamp}.log"
    
    with open(results_file, 'w') as f:
        f.write("AGENTFLOW COMPREHENSIVE TEST RESULTS\n")
        f.write("="*60 + "\n\n")
        f.write(f"Timestamp: {datetime.now().isoformat()}\n")
        f.write(f"Total Tests: {total_tests}\n")
        f.write(f"Passed: {total_passed}\n")
        f.write(f"Failed: {total_failed}\n\n")
        
        for test_file, result in results.items():
            f.write(f"\n{'='*40}\n")
            f.write(f"TEST FILE: {test_file}\n")
            f.write(f"STATUS: {'PASSED' if result['success'] else 'FAILED'}\n")
            f.write(f"{'='*40}\n")
            f.write(result['output'])
            f.write(f"\n{'='*40}\n")
    
    print(f"\n💾 Detailed results saved to: {results_file}")
    
    # Final status
    if failed_files == 0:
        print("\n🎉 ALL TEST SUITES PASSED!")
        return True
    else:
        print(f"\n⚠️  {failed_files} test suites failed. Check details above.")
        return False

if __name__ == "__main__":
    success = main()
    sys.exit(0 if success else 1) 