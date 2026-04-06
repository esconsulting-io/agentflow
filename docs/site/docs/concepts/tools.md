# Tools & Composability

Tools are the atomic units of agent capability. Every action an agent takes — querying a database, sending an email, searching the web — is a tool invocation. AgentFlow's tool system provides a **global registry**, **decorator-based registration**, **approval gates**, and **shared instances** across agents.

## Registering tools

### Decorator-based registration (server-side)

Tools are defined with the `@tool` decorator and automatically discovered by the framework:

```python
from framework.tools.decorators import tool

@tool(
    name="search_accounts",
    description="Search CRM accounts by name, industry, or revenue range",
    agent="RecordsAgent",
    tags=["crm", "search"],
    group="CRM Tools",
    require_approval=False,
)
async def search_accounts(
    query: str,
    industry: str | None = None,
    min_revenue: float | None = None,
    limit: int = 10,
) -> list[dict]:
    """Search and filter CRM accounts."""
    ...
```

### Runtime registration (via SDK)

Register tools dynamically at runtime — pass a function directly and the SDK extracts the name, docstring, and parameter schema automatically:

```python
async def calculate_roi(
    investment: float,
    returns: float,
    period_months: int,
) -> dict:
    """Calculate return on investment with annualized rate."""
    roi = (returns - investment) / investment
    annualized = (1 + roi) ** (12 / period_months) - 1
    return {
        "roi_percentage": round(roi * 100, 2),
        "annualized_rate": round(annualized * 100, 2),
    }

tool = await agent.register_tool(
    calculate_roi,
    tags=["finance", "analytics"],
    require_approval=False,
)
```

## Global tool registry

The tool registry is a **singleton** that deduplicates tool instances across agents:

- Tools with the same name share a single UUID and instance
- Memory-efficient: one tool serves all agents that need it
- Thread-safe with proper locking for concurrent access
- Agent targeting via `agent="AgentName"` binds tools to specific sub-agents

## Tool execution

### Direct execution

Tools can be run independently, outside of an agent conversation:

```bash
POST /agent/{agent_id}/tools/{tool_name}/run
```

```json
{
  "arguments": {
    "query": "Acme",
    "limit": 5
  },
  "stream": true
}
```

### Within agent flow

When an agent decides to use a tool during a conversation, the execution is part of the event stream:

```
data: {"type":"start","call_id":"tool_1","parent_call_id":"agent_1","content":{"name":"search_accounts"},"seq":3}
data: {"type":"end","call_id":"tool_1","content":{"result":[...]},"seq":4}
```

## Approval gates

Any tool can require human approval before execution. When `require_approval=True`, the agent pauses, emits an approval request event, and waits for a user decision:

```python
await agent.register_tool(
    send_contract,
    require_approval=True,
)
```

The approval flow:

1. Agent decides to call `send_contract`
2. Execution pauses; an approval request is created
3. User reviews the tool arguments via the Approvals API
4. User approves or denies
5. If approved, tool executes; if denied, agent is informed and can adjust

### Approval API

```bash
# List pending approvals
GET /api/approvals/pending

# Review a specific approval
GET /api/approvals/{approval_id}

# Approve or deny
POST /api/approvals/{approval_id}/respond
{
  "status": "approved",
  "reason": "Verified the contract details"
}

# Bulk approve/deny
POST /api/approvals/bulk-respond

# Approval statistics per tool
GET /api/approvals/tools/{tool_id}/stats

# Dashboard summary
GET /api/approvals/dashboard/summary
```

## Built-in tool categories

AgentFlow ships with tools across multiple integration domains:

| Category | Tool count | Examples |
|---|---|---|
| **CRM / Records** | 18+ | Account search, opportunity CRUD, contact management, pipeline queries |
| **Email** | 10+ | Draft, send, reply, search, thread management, inbox operations |
| **Meetings** | 8+ | Schedule, availability check, transcript analysis, agenda prep |
| **Research** | 6+ | Web search, company news, SEC filings, industry reports |
| **Tasks** | 6+ | Create, assign, track, prioritize, due date management |
| **Data** | 5+ | SQL queries, report generation, data visualization |
| **Knowledge** | 4+ | KB search, document retrieval, context injection |
| **Internal** | 3+ | Planning, reasoning, reflection (framework capabilities) |

## Result caching and summarizers

Tools that return large structured results (CRM queries, email threads, meeting lists) use the **cache-ref** pattern to stay within LLM context limits:

```python
@tool(
    name="get_account_health",
    description="Get health metrics for a CRM account",
    agent="RecordsAgent",
    cache_ref=True,
    summarizer=summarize_account_health,
)
async def get_account_health(account_id: str) -> dict:
    ...
```

When `cache_ref=True` and a `summarizer` is provided:

1. The full result is stored in a **TTL-scoped result cache** (10 min to 24 hours depending on data volatility)
2. The summarizer produces a **compact dict** (total count, field names, preview rows) — typically ~200 tokens instead of 10,000+
3. The summary is returned to the LLM with a `cache_id` reference
4. A matching **artifact type** is auto-registered so the UI can render the data as a panel
5. The agent can retrieve the full data later via `get_cached_result(cache_id=...)` if needed

This means agents can work with large datasets without context window pressure. See [Artifacts](../concepts/artifacts#summarizers-and-the-caching-layer) for more detail on the summarizer system.

## Tool management API

```bash
# List tools for an agent
GET /agent/{agent_id}/tools

# Get tool details
GET /agent/{agent_id}/tools/{tool_name}

# Register a new tool
POST /agent/{agent_id}/tools

# Execute a tool directly
POST /agent/{agent_id}/tools/{tool_name}/run

# Configure approval settings
PUT /agent/{agent_id}/tools/{tool_name}/approval

# Remove a tool
DELETE /agent/{agent_id}/tools/{tool_name}
```