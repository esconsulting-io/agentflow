#!/usr/bin/env python

import os
import sys
import subprocess

def main():
    """Run the test suite for the agent server."""
    print("Running agent server tests...")
    
    # Run the tests that hit the existing server (assumed to be running on port 8000)
    print("\nStarting tests...\n")
    result = subprocess.run([sys.executable, "-m", "pytest", "-xvs", "test_framework.py"])

    if result.returncode == 0:
        print("\n✅ All tests passed!")
    else:
        print("\n❌ Some tests failed.")
        
    return result.returncode

if __name__ == "__main__":
    sys.exit(main()) 