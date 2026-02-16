# AgentFlow Examples (SDK + Real REST Routes)

This directory contains runnable examples that call the **actual REST routes that exist** in this repo using `httpx` directly.

Important: the current server does **not** expose `POST /agents` (top-level agent creation). Where an example needs an “agent lifecycle”, it creates a **dynamic sub-agent** via `POST /agent/{agent_id}/subagents` and then treats that sub-agent like a normal agent for chat/config/tools/delete.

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

3. Authentication:
   - Local dev easiest: set `DEV_AUTH_BYPASS=true` (see `framework/middleware/auth0_middleware.py`).
   - Otherwise, set `AGENTFLOW_TOKEN` to a valid bearer token; the examples will send it as `Authorization: Bearer ...`.

## Examples

### Quick Start
- **[01_quickstart.py](01_quickstart.py)** - Resolve an existing agent and chat via `POST /agent/{id}/chat`

### Core Concepts
- **[02_agents.py](02_agents.py)** - Dynamic sub-agent lifecycle via real routes (`/agent/*`, `/agent/{id}/subagents`)
- **[03_tools.py](03_tools.py)** - Tool registration + approval + dry-run via `/agent/{id}/tools/*`
- **[04_sub_agents.py](04_sub_agents.py)** - Agent hierarchies via `/agent/{id}/subagents`

### Advanced Patterns
- **[05_agent_configuration.py](05_agent_configuration.py)** - Config updates via `PATCH /agent/{id}/config`
- **[06_streaming.py](06_streaming.py)** - SSE streaming via `POST /agent/{id}/chat` with `stream=true`
- **[07_conversations.py](07_conversations.py)** - Conversation listing/retrieval via `/api/conversations/*`

### Complete Example
- **[08_complete_workflow.py](08_complete_workflow.py)** - Full customer support system with tools and sub-agents

### Discovery and System
- **[09_system_and_discovery.py](09_system_and_discovery.py)** - System health + `/agents` + per-agent tools + conversations

### Advanced Features
- **[10_advanced_features.py](10_advanced_features.py)** - Quick chat, tool registration, typed responses (parsing events)

### Knowledge Bases
- **[11_knowledge_bases.py](11_knowledge_bases.py)** - KB list/search (`/api/knowledge-bases`) + chat with `knowledge_base_ids`
- **[18_knowledge_base_mutations.py](18_knowledge_base_mutations.py)** - KB metadata mutations + files/documents inspection

### Design Documentation
- **[API_DESIGN_NOTES.md](API_DESIGN_NOTES.md)** - API design observations and improvement recommendations

### New Backend Coverage
- **[13_conversation_api.py](13_conversation_api.py)** - Canonical `/api/conversations` list/timeline/llm-format/update/delete workflow
- **[14_attachments_and_vision.py](14_attachments_and_vision.py)** - Attachment upload/list + attachment-aware chat (optional image path)
- **[15_cancellation_and_timeouts.py](15_cancellation_and_timeouts.py)** - Streaming call lifecycle + `/cancel/*` inspection and cancellation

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

