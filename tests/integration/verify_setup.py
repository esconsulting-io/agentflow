#!/usr/bin/env python3
"""
Knowledge Base Test Setup Verification

Checks that all test files are properly set up and ready to run.

Usage:
    python verify_setup.py
"""

import os
import sys
from pathlib import Path

def check_file_exists(file_path: Path, description: str) -> bool:
    """Check if a file exists and report status"""
    if file_path.exists():
        print(f"✅ {description}: {file_path}")
        return True
    else:
        print(f"❌ {description}: {file_path} (MISSING)")
        return False

def check_executable(file_path: Path, description: str) -> bool:
    """Check if a file is executable"""
    if file_path.exists() and os.access(file_path, os.X_OK):
        print(f"✅ {description}: Executable")
        return True
    else:
        print(f"❌ {description}: Not executable")
        return False

def main():
    print("🔍 Knowledge Base Test Setup Verification")
    print("=" * 50)
    
    # Get the test directory
    test_dir = Path(__file__).parent
    print(f"📁 Test directory: {test_dir}")
    
    all_good = True
    
    # Check main test runner
    print(f"\n🚀 Main Test Runner:")
    test_runner = test_dir / "run_all_tests.py"
    all_good &= check_file_exists(test_runner, "Test runner script")
    all_good &= check_executable(test_runner, "Test runner")
    
    # Check unit tests
    print(f"\n🧪 Unit Tests:")
    unit_dir = test_dir / "unit"
    
    fundamentals_py = unit_dir / "test_knowledge_base_fundamentals.py"
    fundamentals_nb = unit_dir / "test_knowledge_base_fundamentals.ipynb"
    search_py = unit_dir / "test_search_features.py"
    search_nb = unit_dir / "test_search_features.ipynb"
    
    all_good &= check_file_exists(fundamentals_py, "Fundamentals Python test")
    all_good &= check_file_exists(fundamentals_nb, "Fundamentals Jupyter notebook")
    all_good &= check_file_exists(search_py, "Search features Python test")
    all_good &= check_file_exists(search_nb, "Search features Jupyter notebook")
    
    all_good &= check_executable(fundamentals_py, "Fundamentals Python test")
    all_good &= check_executable(search_py, "Search features Python test")
    
    # Check integration tests
    print(f"\n🔗 Integration Tests:")
    integration_dir = test_dir / "integration"
    
    integration_py = integration_dir / "test_agent_kb_integration.py"
    integration_nb = integration_dir / "test_agent_kb_integration.ipynb"
    
    all_good &= check_file_exists(integration_py, "Integration Python test")
    all_good &= check_file_exists(integration_nb, "Integration Jupyter notebook")
    all_good &= check_executable(integration_py, "Integration Python test")
    
    # Check API tests
    print(f"\n🌐 API Tests:")
    api_dir = test_dir / "api"
    api_nb = api_dir / "test_kb_endpoints.ipynb"
    
    all_good &= check_file_exists(api_nb, "API endpoints Jupyter notebook")
    
    # Check test fixtures
    print(f"\n📄 Test Fixtures:")
    fixtures_dir = test_dir.parent / "fixtures" / "sample_documents"
    
    sample_files = ["sample1.txt", "sample2.md", "sample3.txt"]
    for sample_file in sample_files:
        sample_path = fixtures_dir / sample_file
        all_good &= check_file_exists(sample_path, f"Sample file {sample_file}")
    
    # Check documentation
    print(f"\n📖 Documentation:")
    readme = test_dir / "README_TESTS.md"
    all_good &= check_file_exists(readme, "Test documentation")
    
    # Summary
    print(f"\n{'='*50}")
    if all_good:
        print("🎉 All test files are properly set up!")
        print("\n🚀 Quick start commands:")
        print("  # Run all tests")
        print("  python run_all_tests.py")
        print("  # Run with verbose output")
        print("  python run_all_tests.py --verbose")
        print("  # Run individual tests")
        print("  python unit/test_knowledge_base_fundamentals.py")
        print("  python unit/test_search_features.py")
        print("  python integration/test_agent_kb_integration.py")
        print("\n📔 For interactive testing:")
        print("  jupyter notebook unit/test_knowledge_base_fundamentals.ipynb")
        return True
    else:
        print("❌ Some files are missing or not properly configured.")
        print("Please check the errors above and fix them before running tests.")
        return False

if __name__ == "__main__":
    success = main()
    sys.exit(0 if success else 1) 