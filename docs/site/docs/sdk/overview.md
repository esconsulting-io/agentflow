# Python SDK

The AgentFlow Python SDK provides a clean, async-first interface for the entire platform. Every REST endpoint is accessible through intuitive Python classes.

## Installation

```bash
pip install agentflow
```

## Quick start

```python
import agentflow as af

# Initialize the client (once per application)
af.Client(
    endpoint="https://your-instance.agentflow.ai",
    token="your-bearer-token",
)

# Get an agent and chat
agent = await af.Agent.get("MainAgent")
response = await agent.run("What meetings do I have this week?")
```

## Core classes

The SDK is organized around primary classes that mirror the platform's building blocks:

| Class | Purpose | Key operations |
|---|---|---|
| [`Client`](#client) | API connection and authentication | Initialize once, shared globally |
| [`Agent`](../sdk/agents) | Create, configure, and run agents | `create`, `get`, `run`, `update`, `delete` |
| [`Tool`](../sdk/tools) | Register and manage agent tools | `create`, `get`, `list`, `execute`, `set_approval` |
| [`KnowledgeBase`](../sdk/knowledge-bases) | Document storage and retrieval | `create`, `get`, `search`, `refresh`, `delete` |
| [`Artifact`](../sdk/artifacts) | Typed agent outputs | `get`, `list_for_conversation`, `update_state`, `download` |
| [`Approval`](../sdk/approvals) | Tool execution approvals | `list_pending`, `get`, `approve`, `deny`, `bulk_respond` |
| [`Batch`](../sdk/batches) | Bulk data processing | `label`, `extract`, `summarize`, `submit`, `get_output` |
| [`Settings`](../sdk/settings) | User preferences | `get`, `update`, `reset` |
| [`Memory`](../sdk/settings) | Persistent memory blocks | `list_blocks`, `get_block`, `update_block` |
| [`Skill`](../sdk/skills) | Discover and inspect agent playbooks | `list`, `get`, `list_for_agent`, `get_content` |
| [`Conversation`](../sdk/conversations) | Multi-turn conversation management | `list`, `get`, `set_title`, `delete` |

## Client

The `Client` class manages the API connection. Initialize it once — all other classes use it automatically:

```python
import agentflow as af

# Explicit configuration
af.Client(
    endpoint="https://your-instance.agentflow.ai",
    token="your-bearer-token",
    timeout=30.0,
)

# Or use environment variables
# AGENTFLOW_ENDPOINT=https://your-instance.agentflow.ai
# AGENTFLOW_TOKEN=your-bearer-token
af.Client()
```

The client is a singleton — subsequent calls to `af.Client()` return the same instance. All SDK classes use `Client.get_instance()` internally.

## Composability pattern

The SDK is designed for composability. Agents, tools, and knowledge bases are independent building blocks that you wire together:

```python
import agentflow as af

af.Client(endpoint="https://your-instance.agentflow.ai")

# Create or retrieve building blocks independently
agent = await af.Agent.get("MainAgent")
kb = await af.KnowledgeBase.create(name="Sales Playbook", url="https://...")

# Compose them
await agent.register_knowledge_base(kb)

# Register custom tools
async def check_inventory(product_id: str) -> dict:
    """Check real-time inventory for a product."""
    return await inventory_service.check(product_id)

await agent.register_tool(check_inventory, require_approval=False)

# Create specialized sub-agents
pricing_agent = await agent.create_sub_agent(
    name="PricingAgent",
    system_prompt="You calculate pricing and discounts...",
    enable_planning=True,
)

# Everything works together
response = await agent.run(
    "Check inventory for SKU-4821 and draft a quote for 500 units"
)
```

## Streaming

The SDK supports streaming for real-time UIs:

```python
async for chunk in await agent.run("Analyze our Q3 pipeline", stream=True):
    print(chunk, end="", flush=True)
```

## Structured output

Parse agent responses directly into typed models:

```python
from pydantic import BaseModel

class DealSummary(BaseModel):
    account_name: str
    deal_value: float
    stage: str
    next_steps: list[str]

summary = await agent.run(
    "Summarize the Acme Corp deal",
    response_model=DealSummary,
)

print(summary.account_name)  # "Acme Corp"
print(summary.deal_value)    # 150000.0
```

## Error handling

The SDK raises standard `httpx` exceptions for HTTP errors:

```python
import httpx

try:
    agent = await af.Agent.get("NonexistentAgent")
except ValueError as e:
    print(f"Agent not found: {e}")
except httpx.HTTPStatusError as e:
    print(f"API error: {e.response.status_code}")
```

## Quick access

For simple one-off interactions, use the module-level convenience functions:

```python
import agentflow as af

af.Client(endpoint="https://your-instance.agentflow.ai")

# Quick chat with default agent (MainAgent)
response = await af.chat("What meetings do I have today?")

# Chat with a specific agent
response = await af.chat("Draft an email to John", agent="EmailsAgent")

# With structured output
from pydantic import BaseModel

class Summary(BaseModel):
    key_points: list[str]
    action_items: list[str]

result = await af.chat("Summarize yesterday's calls", response_model=Summary)
```

`af.run()` is an alias for `af.chat()`.