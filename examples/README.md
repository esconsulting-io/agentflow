# AgentFlow SDK Examples

This directory contains examples demonstrating how to use the AgentFlow SDK to create, configure, and run agents and tools.

## Prerequisites

1. Start the AgentFlow server:
   ```bash
   cd /path/to/agentflow
   source venv/bin/activate
   uvicorn main:app --reload --port 8000
   ```

2. Set up environment variable (optional):
   ```bash
   export AGENTFLOW_ENDPOINT="http://localhost:8000"
   ```

## Examples

### Quick Start
- **[01_quickstart.py](01_quickstart.py)** - Basic agent creation and usage in under 20 lines

### Core Concepts
- **[02_agents.py](02_agents.py)** - Complete guide to agent lifecycle: create, read, update, delete
- **[03_tools.py](03_tools.py)** - Tool creation, registration, and execution
- **[04_sub_agents.py](04_sub_agents.py)** - Building agent hierarchies with sub-agents

### Advanced Patterns
- **[05_agent_configuration.py](05_agent_configuration.py)** - LLM config, capabilities, knowledge bases
- **[06_streaming.py](06_streaming.py)** - Streaming responses for real-time output
- **[07_conversations.py](07_conversations.py)** - Multi-turn conversations with context

### Complete Example
- **[08_complete_workflow.py](08_complete_workflow.py)** - Full customer support system with tools and sub-agents

### Discovery and System
- **[09_system_and_discovery.py](09_system_and_discovery.py)** - System health, listing all agents/tools, conversations

### Advanced Features
- **[10_advanced_features.py](10_advanced_features.py)** - Quick chat, function-based tools, typed responses

### Knowledge Bases
- **[11_knowledge_bases.py](11_knowledge_bases.py)** - KB creation, search, and agent integration

### Design Documentation
- **[API_DESIGN_NOTES.md](API_DESIGN_NOTES.md)** - API design observations and improvement recommendations

## Running Examples

```bash
# From the project root
cd examples
python 01_quickstart.py
```

Or run with asyncio:
```python
import asyncio
from examples.01_quickstart import main
asyncio.run(main())
```

## API Design Notes

The SDK follows these principles:
- **Async-first**: All operations are async for non-blocking I/O
- **Fluent interface**: Methods return `self` for chaining where appropriate
- **Sensible defaults**: Most parameters are optional with good defaults
- **Explicit over implicit**: No magic - what you see is what you get

