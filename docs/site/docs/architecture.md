# Architecture

AgentFlow is built around a **delegation-first orchestration model**. A central agent receives every user request and routes it to the specialized sub-agent that owns the domain — never attempting to handle domain actions directly.

## System overview

```mermaid
graph TD
    Client["Client (SDK)"] <-->|"REST / SSE"| API["API Endpoints"]
    API <--> Main["MainAgent (Orchestrator)"]

    Main --> Emails["EmailsAgent"]
    Main --> Meetings["MeetingsAgent"]
    Main --> Research["ResearchAgent"]
    Main --> Records["RecordsAgent"]

    Emails --> GmailTools["Gmail Tools"]
    Meetings --> CalendarTools["Calendar Tools"]
    Research --> WebSearch["Web Search"]
    Records --> CRMTools["CRM Tools"]

    subgraph infra ["Shared Infrastructure"]
        ToolRegistry["Tool Registry"]
        KnowledgeBases["Knowledge Bases"]
        Approvals["Approvals"]
        Memory["Memory"]
        SSE["SSE Streaming"]
    end
```

## The orchestration model

### MainAgent: the router

`MainAgent` is the entry point for all user interactions. It has **no domain tools of its own** — its only job is to understand the request and delegate to the right sub-agent:

| Request type | Routed to | Example |
|---|---|---|
| Email operations | `EmailsAgent` | "Draft an email to Sarah about the proposal" |
| Task management | `TasksAgent` | "Create a follow-up task for the Acme call" |
| Calendar & meetings | `MeetingsAgent` | "What's on my calendar tomorrow?" |
| Research & intelligence | `ResearchAgent` | "Find recent SEC filings for Acme Corp" |
| CRM & records | `RecordsAgent` | "Show me open opportunities over $100K" |

Multi-part requests are decomposed automatically. "Draft an email and create a follow-up task" triggers sequential delegation to `EmailsAgent` then `TasksAgent`.

### Sub-agents: domain specialists

Each sub-agent is a fully autonomous agent with:

- Its own **system prompt** optimized for the domain
- A dedicated **tool set** (e.g., `EmailsAgent` has Gmail tools; `RecordsAgent` has CRM query tools)
- Optional **knowledge bases** for domain-specific RAG
- Configurable **capabilities** — planning, reflection, retrieval can be toggled per agent
- Independent **LLM configuration** — different models or parameters per agent

### Call hierarchy

Every execution produces a **tree of events** with explicit parent-child relationships:

```mermaid
graph TD
    A["MainAgent — root_call_id: call_1"] --> B["RecordsAgent — call_id: call_2"]
    B --> C["query_accounts — call_id: call_3"]
    B --> D["query_opportunities — call_id: call_4"]
```

Each event carries `call_id`, `parent_call_id`, and `root_call_id`, making it possible to reconstruct the full execution trace, attribute costs, and build timeline UIs.

## Tool system

Tools are the atomic units of capability. They're registered with a decorator and automatically discovered by the agents that need them.

### Global tool registry

The tool registry ensures **zero duplication** — tools with the same name share a single instance across all agents:

```python
@tool(
    name="search_accounts",
    description="Search CRM accounts by name or criteria",
    agent="RecordsAgent",
    tags=["crm", "search"],
    require_approval=False,
)
async def search_accounts(query: str, limit: int = 10) -> list[dict]:
    results = await crm.search("Account", query, limit=limit)
    return results
```

Key properties:
- **Decorator-based registration** — `@tool()` handles discovery, schema generation, and agent targeting
- **Agent targeting** — `agent="RecordsAgent"` binds the tool to a specific sub-agent
- **Approval gates** — `require_approval=True` pauses execution for human confirmation
- **Shared instances** — tools are singletons in the registry; no memory waste from duplication
- **Thread-safe** — concurrent access with proper locking

### Tool categories

AgentFlow ships with tools across multiple domains:

| Category | Examples |
|---|---|
| **CRM / Records** | Account search, opportunity management, contact lookup, pipeline queries |
| **Email** | Draft, send, reply, search inbox, manage threads |
| **Meetings** | Schedule, check availability, transcript analysis, calendar management |
| **Research** | Web search, company news, SEC filings, industry intelligence |
| **Tasks** | Create, assign, track, prioritize, follow-up management |
| **Knowledge** | Search knowledge bases, document retrieval |
| **Data** | Query execution, report generation, data visualization |
| **Internal** | Planning, reasoning, reflection (framework capabilities exposed as tools) |

## Knowledge & retrieval

Knowledge bases provide agents with access to your organization's documents and data through vector search.

- **PGVector** storage with tenant isolation
- **Hybrid search** combining semantic (embedding-based) and keyword (BM25-style) retrieval
- **HyDE** (Hypothetical Document Embeddings) for improved recall
- **MMR** (Maximal Marginal Relevance) for result diversity
- **Agent-scoped binding** — attach knowledge bases to specific agents
- **Configurable chunking** — control chunk size, overlap, and strategy per KB

## Streaming architecture

All agent executions support **Server-Sent Events (SSE)** for real-time streaming:

- Every event has a `seq` number for deterministic client-side ordering
- Events carry `call_id` / `parent_call_id` / `root_call_id` for hierarchy reconstruction
- **Cooperative cancellation** — cancel any execution mid-stream without corrupting state
- **Back-pressure** — configurable max concurrent SSE connections per replica (default: 200)
- **Connection lifecycle** — heartbeats, timeout protection (30 min default), automatic cleanup
- **Client disconnect detection** — agent execution is cancelled when the client disconnects, preventing wasted LLM tokens

## Authentication & multi-tenancy

- **Auth0 JWT** bearer tokens for all authenticated endpoints
- **Database-per-tenant** isolation on PostgreSQL/Aurora
- **CORS** with per-domain regex matching for deployment domains
- **Dev auth bypass** for local development (`DEV_AUTH_BYPASS=true`)

## Deployment model

AgentFlow runs as a FastAPI application with configurable worker modes:

| Mode | Role |
|---|---|
| `web` | Serves HTTP/SSE requests |
| `worker` | Runs background jobs (batch processing, scheduled tasks, cleanup) |
| `all` | Both web and worker in a single process (development) |

Health probes:
- `GET /health` — liveness check (API + memory)
- `GET /ready` — readiness check (verifies database connectivity)