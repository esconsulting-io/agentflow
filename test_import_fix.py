#!/usr/bin/env python3
"""
Simple test to verify the import fix works.
"""

import sys
import os

# Add the current directory to Python path
sys.path.insert(0, os.path.dirname(__file__))

def test_timeout_utils_import():
    """Test that timeout_utils can be imported from the correct path."""
    try:
        from framework.knowledge.internals.timeout_utils import (
            TimeoutCategory,
            timeout_manager,
        )
        print("✅ Successfully imported timeout_utils from correct path")
        return True
    except ImportError as e:
        print(f"❌ Failed to import timeout_utils from correct path: {e}")
        return False

def test_old_path_fails():
    """Test that the old incorrect path fails."""
    try:
        from framework.knowledge.utils.timeout_utils import (
            TimeoutCategory,
            timeout_manager,
        )
        print("❌ Old path should fail but didn't!")
        return False
    except (ImportError, ModuleNotFoundError):
        print("✅ Old path correctly fails (as expected)")
        return True
    except Exception as e:
        print(f"❌ Unexpected error testing old path: {e}")
        return False

def test_retrieval_imports():
    """Test that retrieval tool can import without triggering import errors."""
    try:
        from tools.internal.retrieval import retrieval, search_knowledge_bases
        print("✅ Successfully imported retrieval functions")
        return True
    except ImportError as e:
        print(f"❌ Failed to import retrieval: {e}")
        return False

def main():
    print("Testing import fixes...")
    print()

    all_passed = True

    # Test 1: Correct timeout_utils import
    if not test_timeout_utils_import():
        all_passed = False

    print()

    # Test 2: Old path should fail
    if not test_old_path_fails():
        all_passed = False

    print()

    # Test 3: Retrieval imports
    if not test_retrieval_imports():
        all_passed = False

    print()
    if all_passed:
        print("🎉 All import tests passed! The fix is working.")
        return 0
    else:
        print("💥 Some import tests failed.")
        return 1

if __name__ == "__main__":
    sys.exit(main())
