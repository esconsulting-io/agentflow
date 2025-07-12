#!/usr/bin/env python3
"""
AgentFlow Documentation Setup Script

This script sets up the complete documentation system for AgentFlow,
including all the necessary components and configurations.
"""

import os
import sys
import subprocess
from pathlib import Path

def run_command(cmd: str, cwd: str = None) -> bool:
    """Run a command and return success status."""
    try:
        result = subprocess.run(cmd, shell=True, cwd=cwd, capture_output=True, text=True)
        if result.returncode == 0:
            print(f"✅ {cmd}")
            return True
        else:
            print(f"❌ {cmd}")
            print(f"   Error: {result.stderr}")
            return False
    except Exception as e:
        print(f"❌ {cmd}")
        print(f"   Exception: {e}")
        return False

def check_dependencies():
    """Check if all required dependencies are installed."""
    print("🔍 Checking dependencies...")
    
    required_packages = [
        "fastapi",
        "openapipages", 
        "fastapi-code-samples",
        "mkdocs",
        "mkdocs-material",
        "mkdocs-swagger-ui-tag"
    ]
    
    missing_packages = []
    
    for package in required_packages:
        try:
            __import__(package.replace("-", "_"))
            print(f"✅ {package}")
        except ImportError:
            missing_packages.append(package)
            print(f"❌ {package} - Missing")
    
    if missing_packages:
        print(f"\n📦 Installing missing packages: {', '.join(missing_packages)}")
        cmd = f"pip install {' '.join(missing_packages)}"
        if run_command(cmd):
            print("✅ All dependencies installed successfully!")
        else:
            print("❌ Failed to install dependencies")
            return False
    
    return True

def create_docs_structure():
    """Create the documentation directory structure."""
    print("\n📁 Creating documentation structure...")
    
    docs_dirs = [
        "docs",
        "docs/api",
        "docs/api/interactive", 
        "docs/getting-started",
        "docs/guides",
        "docs/examples",
        "docs/sdks",
        "docs/stylesheets",
        "docs/javascripts",
        "docs/overrides",
        "docs/generated"
    ]
    
    for dir_path in docs_dirs:
        Path(dir_path).mkdir(parents=True, exist_ok=True)
        print(f"✅ Created: {dir_path}")
    
    return True

def create_basic_docs():
    """Create basic documentation files."""
    print("\n📝 Creating basic documentation files...")
    
    # Create index.md
    index_content = """# AgentFlow API Documentation

Welcome to the comprehensive documentation for AgentFlow, a powerful AI agent framework designed for building production-ready AI applications.

## What is AgentFlow?

AgentFlow is a modern Python framework that provides:

- **🤖 Agent Management**: Create, configure, and manage AI agents with different capabilities
- **📚 Knowledge Bases**: Upload documents and create searchable knowledge bases  
- **🔧 Tool Integration**: Register and use custom tools with agents
- **🏗️ Sub-Agent Support**: Create hierarchical agent structures
- **⚡ Streaming Support**: Real-time streaming responses for interactive experiences
- **🚀 Production Ready**: Built-in monitoring, logging, and error handling

## Quick Navigation

### 🚀 Getting Started
- [Quick Start](getting-started/quick-start.md) - Get up and running in minutes
- [Installation](getting-started/installation.md) - Detailed installation guide
- [Configuration](getting-started/configuration.md) - Configure your environment
- [First Agent](getting-started/first-agent.md) - Create your first AI agent

### 📖 API Reference
- [Overview](api/overview.md) - API overview and concepts
- [Agents](api/agents.md) - Agent management endpoints
- [Tools](api/tools.md) - Tool integration and execution
- [Knowledge Bases](api/knowledge-bases.md) - Document management and search
- [Streaming](api/streaming.md) - Real-time streaming responses

### 🎮 Interactive API Documentation
- [Swagger UI](api/interactive/swagger.md) - Interactive API testing
- [ReDoc](api/interactive/redoc.md) - Clean, responsive documentation
- [Scalar](api/interactive/scalar.md) - Modern, beautiful API docs
- [Elements](api/interactive/elements.md) - Comprehensive documentation platform
- [RapiDoc](api/interactive/rapidoc.md) - Feature-rich customizable docs

### 📚 Guides & Examples
- [Agent Development](guides/agent-development.md) - Build custom agents
- [Tool Creation](guides/tool-creation.md) - Create custom tools
- [Knowledge Base Setup](guides/knowledge-base-setup.md) - Set up knowledge bases
- [Production Deployment](guides/production.md) - Deploy to production

## API Endpoints Quick Reference

| Endpoint | Method | Description |
|----------|--------|-------------|
| `/agents` | GET | List all agents |
| `/agents` | POST | Create new agent |
| `/agent/{id}/chat` | POST | Chat with agent |
| `/agent/{id}/run` | POST | Run agent task |
| `/knowledge-bases` | GET | List knowledge bases |
| `/knowledge-bases` | POST | Create knowledge base |
| `/tools` | GET | List all tools |
| `/health` | GET | Health check |

## Live API Documentation

The AgentFlow API provides multiple interactive documentation interfaces:

- **[Swagger UI](/docs)** - Default interactive documentation
- **[ReDoc](/redoc)** - Alternative clean documentation
- **[Scalar](/docs/scalar)** - Modern documentation interface
- **[Elements](/docs/elements)** - Comprehensive documentation platform
- **[RapiDoc](/docs/rapidoc)** - Feature-rich documentation

## Support & Community

- **GitHub**: [SynclyUS/agentflow](https://github.com/SynclyUS/agentflow)
- **Issues**: [Report bugs or request features](https://github.com/SynclyUS/agentflow/issues)
- **Discussions**: [Community discussions](https://github.com/SynclyUS/agentflow/discussions)

## License

AgentFlow is released under the MIT License. See [LICENSE](https://github.com/SynclyUS/agentflow/blob/main/LICENSE) for details.
"""
    
    with open("docs/index.md", "w") as f:
        f.write(index_content)
    print("✅ Created: docs/index.md")
    
    # Create API overview
    api_overview_content = """# API Overview

The AgentFlow API is a RESTful API that provides comprehensive access to all AgentFlow functionality.

## Base URL

```
http://localhost:8000  # Development
https://api.agentflow.dev  # Production (when available)
```

## Authentication

Currently, the API is open for development. Authentication will be added in future versions.

## Content Types

The API accepts and returns JSON data:

- **Request Content-Type**: `application/json`
- **Response Content-Type**: `application/json`

## API Specification

The complete OpenAPI specification is available at:
- JSON format: `/openapi.json`
- Interactive docs: `/docs`, `/redoc`, `/docs/scalar`, etc.

## Interactive Documentation

<swagger-ui src="/openapi.json"/>

## Rate Limiting

No rate limits are currently enforced, but they may be added in production deployments.

## Error Handling

The API uses standard HTTP status codes. See [Error Handling](error-handling.md) for details.
"""
    
    with open("docs/api/overview.md", "w") as f:
        f.write(api_overview_content)
    print("✅ Created: docs/api/overview.md")
    
    return True

def test_documentation():
    """Test the documentation system."""
    print("\n🧪 Testing documentation system...")
    
    # Test FastAPI app import
    try:
        sys.path.append(".")
        from main import app
        print("✅ FastAPI app imported successfully")
    except Exception as e:
        print(f"❌ Failed to import FastAPI app: {e}")
        return False
    
    # Test OpenAPI spec generation
    try:
        openapi_spec = app.openapi()
        if openapi_spec and "paths" in openapi_spec:
            print("✅ OpenAPI spec generated successfully")
        else:
            print("❌ Invalid OpenAPI spec")
            return False
    except Exception as e:
        print(f"❌ Failed to generate OpenAPI spec: {e}")
        return False
    
    # Test documentation routes
    try:
        from docs.api_docs import add_documentation_routes
        print("✅ Documentation routes module imported successfully")
    except Exception as e:
        print(f"❌ Failed to import documentation routes: {e}")
        return False
    
    return True

def generate_initial_docs():
    """Generate initial documentation."""
    print("\n🔄 Generating initial documentation...")
    
    # Run the documentation generator
    if run_command("python scripts/generate_docs.py"):
        print("✅ Initial documentation generated successfully")
        return True
    else:
        print("❌ Failed to generate initial documentation")
        return False

def main():
    """Main setup function."""
    print("🚀 Setting up AgentFlow Documentation System")
    print("=" * 50)
    
    # Check dependencies
    if not check_dependencies():
        print("❌ Dependency check failed")
        return False
    
    # Create documentation structure
    if not create_docs_structure():
        print("❌ Failed to create documentation structure")
        return False
    
    # Create basic documentation files
    if not create_basic_docs():
        print("❌ Failed to create basic documentation files")
        return False
    
    # Test the documentation system
    if not test_documentation():
        print("❌ Documentation system test failed")
        return False
    
    # Generate initial documentation
    if not generate_initial_docs():
        print("❌ Failed to generate initial documentation")
        return False
    
    print("\n" + "=" * 50)
    print("🎉 Documentation system setup complete!")
    print("\n📚 Available documentation:")
    print("- MkDocs site: run `mkdocs serve` to start local server")
    print("- FastAPI docs: start server and visit /docs, /redoc, etc.")
    print("- Generated docs: check docs/generated/ directory")
    print("- GitHub Pages: will be deployed automatically on push to main")
    
    print("\n🚀 Next steps:")
    print("1. Start the FastAPI server: python main.py")
    print("2. Visit http://localhost:8000/docs/overview for documentation")
    print("3. Start MkDocs: mkdocs serve")
    print("4. Visit http://localhost:8001 for comprehensive docs")
    
    return True

if __name__ == "__main__":
    success = main()
    sys.exit(0 if success else 1) 