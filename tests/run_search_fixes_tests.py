#!/usr/bin/env python3
"""
Search Fixes Test Runner

Quick script to validate the 4 major search architecture fixes:
1. Search type validation fix
2. RRF implementation  
3. BM25 incremental updates
4. ChromaDB integration improvements

Usage:
    python agentflow/tests/run_search_fixes_tests.py
    
    # Or with verbose output:
    python agentflow/tests/run_search_fixes_tests.py --verbose
    
    # Or using pytest directly:
    pytest agentflow/tests/core/test_search_fixes.py -v
"""

import sys
import os
import asyncio
import argparse
from pathlib import Path

# Add agentflow root to path
current_dir = Path(__file__).parent
agentflow_root = current_dir.parent
sys.path.insert(0, str(agentflow_root))

def main():
    parser = argparse.ArgumentParser(description="Run search fixes validation tests")
    parser.add_argument("--verbose", "-v", action="store_true", help="Verbose output")
    parser.add_argument("--test", "-t", help="Run specific test (optional)")
    args = parser.parse_args()
    
    # Change to agentflow directory for proper imports
    os.chdir(agentflow_root)
    
    print("🔍 Search Fixes Test Runner")
    print("=" * 50)
    print("Testing 4 major fixes:")
    print("1. ✅ Search type validation (keyword vs hybrid)")
    print("2. ✅ Reciprocal Rank Fusion (RRF)")  
    print("3. ✅ BM25 incremental updates")
    print("4. ✅ ChromaDB integration improvements")
    print()
    
    # Try to run with pytest first
    try:
        import pytest
        
        test_args = ["tests/core/test_search_fixes.py"]
        
        if args.verbose:
            test_args.append("-v")
            test_args.append("-s")  # Don't capture output
            
        if args.test:
            test_args.append(f"-k {args.test}")
            
        print(f"Running: pytest {' '.join(test_args)}")
        print()
        
        # Run pytest
        exit_code = pytest.main(test_args)
        
        if exit_code == 0:
            print("\n🎉 All search fixes tests passed!")
            print("\nSummary of validated fixes:")
            print("✅ Search types now map correctly to implementations")
            print("✅ RRF properly fuses results from multiple queries") 
            print("✅ BM25 updates incrementally (O(n) instead of O(n²))")
            print("✅ ChromaDB supports all search types and uses pre-computed embeddings")
        else:
            print(f"\n❌ Some tests failed (exit code: {exit_code})")
            print("Check the output above for details.")
            
        return exit_code
        
    except ImportError:
        print("❌ pytest not available. Please install it:")
        print("pip install pytest pytest-asyncio")
        return 1
    except Exception as e:
        print(f"❌ Error running tests: {e}")
        return 1

if __name__ == "__main__":
    exit_code = main()
    sys.exit(exit_code)