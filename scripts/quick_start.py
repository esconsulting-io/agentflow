#!/usr/bin/env python3
"""
AgentFlow Quick Start Script

One-command setup for new developers to get AgentFlow running quickly.
This script handles environment setup, dependency installation, and validation.
"""

import os
import subprocess
import sys
from pathlib import Path


def run_command(cmd: str, cwd: str = ".") -> bool:
    """Run a command and return success status."""
    try:
        result = subprocess.run(
            cmd,
            shell=True,
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=300,  # 5 minute timeout
        )
        if result.returncode == 0:
            print(f"✅ {cmd}")
            return True
        else:
            print(f"❌ {cmd}")
            print(f"   Error: {result.stderr}")
            return False
    except subprocess.TimeoutExpired:
        print(f"❌ {cmd} (timeout)")
        return False
    except Exception as e:
        print(f"❌ {cmd}")
        print(f"   Exception: {e}")
        return False


def check_python_version() -> bool:
    """Check if Python version is 3.11+."""
    if sys.version_info < (3, 11):
        print(
            f"❌ Python 3.11+ required, found {sys.version_info.major}.{sys.version_info.minor}"
        )
        return False
    print(f"✅ Python {sys.version_info.major}.{sys.version_info.minor} detected")
    return True


def check_environment_file() -> bool:
    """Check if .env file exists and has required variables."""
    env_file = Path(".env")
    if not env_file.exists():
        print("❌ .env file not found")
        print("   Creating .env file from template...")

        # Create basic .env file
        env_content = """# AgentFlow Configuration
OPENAI_API_KEY=your-openai-api-key-here
LOG_LEVEL=INFO
ENVIRONMENT=development

# Weather API Configuration
OPENWEATHER_API_KEY=your-openweather-api-key-here

# Optional: Salesforce Configuration
# SALESFORCE_USERNAME=your-sf-username
# SALESFORCE_PASSWORD=your-sf-password
# SALESFORCE_SECURITY_TOKEN=your-sf-token
"""
        env_file.write_text(env_content)
        print("✅ Created .env file template")
        print("   Please add your OPENAI_API_KEY to the .env file")
        return False

    # Check for required variables
    env_content = env_file.read_text()
    if "OPENAI_API_KEY=your-openai-api-key-here" in env_content:
        print("❌ Please set your OPENAI_API_KEY in the .env file")
        return False

    if "OPENAI_API_KEY=" not in env_content:
        print("❌ OPENAI_API_KEY not found in .env file")
        return False

    print("✅ .env file configured")
    return True


def install_dependencies() -> bool:
    """Install Python dependencies."""
    print("📦 Installing Python dependencies...")

    # Check if we're in a virtual environment
    if sys.prefix == sys.base_prefix:
        print("⚠️  Not in a virtual environment. Consider using one.")
        response = input("Continue anyway? (y/N): ")
        if response.lower() != "y":
            return False

    # Install requirements
    requirements_file = Path("config/requirements.txt")
    if requirements_file.exists():
        return run_command("pip install -r config/requirements.txt")
    else:
        print("❌ config/requirements.txt not found")
        return False


def validate_installation() -> bool:
    """Validate that AgentFlow can be imported and basic functionality works."""
    print("🔍 Validating installation...")

    # Test basic imports
    try:
        sys.path.insert(0, str(Path.cwd()))
        from framework.agents.agent import Agent
        from framework.knowledge.knowledge_base import KnowledgeBase
        from framework.tools.tool import Tool

        print("✅ Core imports successful")
    except ImportError as e:
        print(f"❌ Import error: {e}")
        return False

    # Test environment variables
    from dotenv import load_dotenv

    load_dotenv()

    openai_key = os.getenv("OPENAI_API_KEY")
    if not openai_key or openai_key == "your-openai-api-key-here":
        print("❌ OPENAI_API_KEY not properly configured")
        return False

    if not openai_key.startswith("sk-"):
        print("❌ OPENAI_API_KEY does not appear to be valid")
        return False

    print("✅ Environment variables configured")
    return True


def start_server() -> bool:
    """Start the AgentFlow server."""
    print("🚀 Starting AgentFlow server...")
    print("   Server will start on http://localhost:8000")
    print("   Press Ctrl+C to stop the server")

    try:
        subprocess.run(
            [
                sys.executable,
                "-m",
                "uvicorn",
                "main:app",
                "--host",
                "0.0.0.0",
                "--port",
                "8000",
                "--reload",
            ]
        )
        return True
    except KeyboardInterrupt:
        print("\n✅ Server stopped")
        return True
    except Exception as e:
        print(f"❌ Failed to start server: {e}")
        return False


def main():
    """Main setup function."""
    print("🚀 AgentFlow Quick Start")
    print("=" * 40)

    # Check if we're in the right directory
    if not Path("main.py").exists():
        print(
            "❌ main.py not found. Please run this script from the agentflow directory."
        )
        sys.exit(1)

    setup_steps = [
        ("Check Python Version", check_python_version),
        ("Check Environment File", check_environment_file),
        ("Install Dependencies", install_dependencies),
        ("Validate Installation", validate_installation),
    ]

    print("\n📋 Setup Steps:")
    for i, (name, _) in enumerate(setup_steps, 1):
        print(f"  {i}. {name}")

    print("\n🔧 Running Setup...")

    # Run setup steps
    for step_name, step_func in setup_steps:
        print(f"\n▶️  {step_name}")
        if not step_func():
            print(f"\n❌ Setup failed at: {step_name}")
            print("Please fix the issues above and run the script again.")
            sys.exit(1)

    print("\n✅ Setup completed successfully!")
    print("\n🎯 Next Steps:")
    print("1. Start the server: python main.py")
    print("2. Open your browser to: http://localhost:8000")
    print("3. Check the API docs at: http://localhost:8000/docs")
    print("4. Run health checks: python scripts/dev_utils.py")

    # Ask if user wants to start the server now
    start_now = input("\n🚀 Start the server now? (y/N): ")
    if start_now.lower() == "y":
        start_server()
    else:
        print(
            "\n✅ Setup complete! Run 'python main.py' when ready to start the server."
        )


if __name__ == "__main__":
    main()
