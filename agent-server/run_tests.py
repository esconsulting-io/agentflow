#!/usr/bin/env python

import os
import sys
import subprocess

def main():
    """Run the test suite for the agent server."""
    print("Running agent server tests...")
    
    # Check if required dependencies are installed
    try:
        import pytest
        import httpx
    except ImportError:
        print("Installing test dependencies...")
        subprocess.check_call([sys.executable, "-m", "pip", "install", "-r", "test_requirements.txt"])
    
    # Run the tests
    print("\nStarting tests...\n")
    result = subprocess.run([sys.executable, "-m", "pytest", "-xvs", "test_agent.py"])
    
    if result.returncode == 0:
        print("\n✅ All tests passed!")
    else:
        print("\n❌ Some tests failed.")
        
    return result.returncode

if __name__ == "__main__":
    sys.exit(main()) 