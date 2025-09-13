#!/usr/bin/env python3
"""
AgentFlow Environment Validation Script

Quick validation of the AgentFlow environment to ensure everything is properly configured.
"""

import os
import sys
import importlib
from pathlib import Path
from typing import List, Tuple, Dict, Any

def check_python_version() -> Tuple[bool, str]:
    """Check Python version."""
    if sys.version_info >= (3, 11):
        return True, f"✅ Python {sys.version_info.major}.{sys.version_info.minor}"
    else:
        return False, f"❌ Python {sys.version_info.major}.{sys.version_info.minor} (3.11+ required)"

def check_required_packages() -> List[Tuple[str, bool, str]]:
    """Check required Python packages."""
    required_packages = [
        "fastapi",
        "uvicorn",
        "openai",
        "pydantic",
        "python-dotenv",
        "httpx",
        "aiofiles",
        "sentence-transformers",
        "chromadb",
        "faiss-cpu",
        "PyPDF2",
        "python-docx",
        "simple-salesforce"
    ]
    
    results = []
    for package in required_packages:
        try:
            importlib.import_module(package.replace("-", "_"))
            results.append((package, True, "✅ Installed"))
        except ImportError:
            results.append((package, False, "❌ Missing"))
    
    return results

def check_environment_variables() -> List[Tuple[str, bool, str]]:
    """Check required environment variables."""
    # Load .env file if it exists
    env_file = Path(".env")
    if env_file.exists():
        from dotenv import load_dotenv
        load_dotenv()
    
    required_vars = [
        ("OPENAI_API_KEY", True),
        ("LOG_LEVEL", False),
        # GraphQL default profile (optional but recommended)
        ("GRAPHQL_DEFAULT_URL", False),
        ("GRAPHQL_DEFAULT_BEARER_TOKEN", False),
        # Backward compatibility for tasks (optional)
        ("TASKS_GRAPHQL_URL", False),
        ("BEARER_TOKEN", False),
        # Salesforce (optional)
        ("SALESFORCE_USERNAME", False),
        ("SALESFORCE_PASSWORD", False),
        ("SALESFORCE_SECURITY_TOKEN", False),
        # Google Drive (optional)
        ("GOOGLE_APPLICATION_CREDENTIALS", False),
        ("GDRIVE_SERVICE_ACCOUNT_JSON", False),
        ("GDRIVE_IMPERSONATE_USER", False),
        ("GDRIVE_DEFAULT_DRIVE_ID", False),
        ("GDRIVE_INCLUDE_ALL_DRIVES", False),
    ]
    
    results = []
    for var_name, is_required in required_vars:
        value = os.getenv(var_name)
        if value:
            if var_name == "OPENAI_API_KEY":
                if value.startswith("sk-"):
                    results.append((var_name, True, "✅ Set (valid format)"))
                else:
                    results.append((var_name, False, "❌ Set (invalid format)"))
            else:
                results.append((var_name, True, "✅ Set"))
        else:
            if is_required:
                results.append((var_name, False, "❌ Missing (required)"))
            else:
                results.append((var_name, True, "⚪ Not set (optional)"))
    
    return results

def check_file_structure() -> List[Tuple[str, bool, str]]:
    """Check required files and directories."""
    required_paths = [
        ("main.py", True),
        ("config/requirements.txt", True),
        ("framework/", True),
        ("agents/", True),
        ("tools/", True),
        ("config/", True),
        ("app/", True),
        (".env", False),
        ("uploads/", False),
    ]
    
    results = []
    for path_name, is_required in required_paths:
        path = Path(path_name)
        if path.exists():
            results.append((path_name, True, "✅ Found"))
        else:
            if is_required:
                results.append((path_name, False, "❌ Missing (required)"))
            else:
                results.append((path_name, True, "⚪ Not found (optional)"))
    
    return results

def check_server_port() -> Tuple[bool, str]:
    """Check if port 8000 is available."""
    import socket
    
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind(('localhost', 8000))
            return True, "✅ Port 8000 available"
    except OSError:
        return False, "❌ Port 8000 in use"

def main():
    """Run all validation checks."""
    print("🔍 AgentFlow Environment Validation")
    print("=" * 40)
    
    # Python version
    py_ok, py_msg = check_python_version()
    print(f"\n🐍 Python Version: {py_msg}")
    
    # Required packages
    print(f"\n📦 Required Packages:")
    package_results = check_required_packages()
    all_packages_ok = True
    for package, ok, msg in package_results:
        print(f"  {package:20} {msg}")
        if not ok:
            all_packages_ok = False
    
    # Environment variables
    print(f"\n🌍 Environment Variables:")
    env_results = check_environment_variables()
    all_env_ok = True
    for var, ok, msg in env_results:
        print(f"  {var:25} {msg}")
        if not ok:
            all_env_ok = False
    
    # File structure
    print(f"\n📁 File Structure:")
    file_results = check_file_structure()
    all_files_ok = True
    for file_path, ok, msg in file_results:
        print(f"  {file_path:20} {msg}")
        if not ok:
            all_files_ok = False
    
    # Server port
    port_ok, port_msg = check_server_port()
    print(f"\n🌐 Server Port: {port_msg}")
    
    # Overall status
    print(f"\n" + "=" * 40)
    overall_ok = py_ok and all_packages_ok and all_env_ok and all_files_ok and port_ok
    
    if overall_ok:
        print("🎉 Environment validation PASSED!")
        print("✅ AgentFlow is ready to run")
        print("\n🚀 To start the server:")
        print("   python main.py")
        print("\n📚 To access documentation:")
        print("   http://localhost:8000/docs")
    else:
        print("❌ Environment validation FAILED!")
        print("Please fix the issues above before running AgentFlow.")
        
        # Provide helpful suggestions
        if not all_packages_ok:
            print("\n💡 To install missing packages:")
            print("   pip install -r config/requirements.txt")
        
        if not all_env_ok:
            print("\n💡 To configure environment:")
            print("   1. Copy .env.example to .env")
            print("   2. Add your OPENAI_API_KEY to .env")
        
        if not port_ok:
            print("\n💡 To free port 8000:")
            print("   lsof -ti:8000 | xargs kill -9")
    
    return 0 if overall_ok else 1

if __name__ == "__main__":
    sys.exit(main()) 