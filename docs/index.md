# AgentFlow API Documentation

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
