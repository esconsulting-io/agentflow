# AgentFlow

Everyone building with AI is focused on the model — which one, which version, which provider. But the model is increasingly table stakes. What determines whether an agent actually works in production is the system around it: **the harness**.

The harness is everything the model can't be on its own — tools, memory, orchestration, state, approvals, and guardrails. AgentFlow is that harness, purpose-built for multi-agent systems and ready to deploy the day you install it.

Most AI deployments give you one model and a list of tools. AgentFlow gives you a **coordinated team of specialized agents** — each with its own domain, tools, and knowledge — orchestrated by a central dispatcher that routes every request to the right expert automatically.

## Built like a team, not a chatbot

The orchestrator has one rule: **delegate, never guess.** Every request goes to the agent that owns that domain and has the tools to execute it.

| Request type | Delegated to |
|---|---|
| Email: read, draft, send, manage inbox | **EmailsAgent** |
| Tasks: create, assign, track, follow-ups | **TasksAgent** |
| Meetings: schedule, availability, transcripts | **MeetingsAgent** |
| Research: web search, SEC filings, news | **ResearchAgent** |
| CRM records: accounts, contacts, pipelines | **RecordsAgent** |

Multi-part requests are decomposed automatically. "Draft an email and create a follow-up task" triggers sequential delegation to `EmailsAgent` then `TasksAgent`. The orchestrator delegates rather than guesses — if it doesn't have a sub-agent with the right tools, it says so instead of fabricating an answer.

## Everything is composable

Agents, tools, knowledge bases, and capabilities are independent building blocks. Wire them together in a few lines:

```python
import agentflow as af

af.Client(endpoint="https://your-instance.agentflow.ai")

agent = await af.Agent.get("MainAgent")

# Attach a knowledge base
kb = await af.KnowledgeBase.create(
    name="Product Docs",
    url="https://docs.example.com",
)
await agent.register_knowledge_base(kb)

# Register a custom tool
async def lookup_order(order_id: str) -> dict:
    """Look up order status from internal system."""
    return await internal_api.get_order(order_id)

await agent.register_tool(lookup_order, require_approval=True)

# Chat — the agent uses its tools and knowledge automatically
response = await agent.run("What's the status of order #4821?")
```

## Production is the problem. AgentFlow solves it.

Prototypes are easy. Production is the problem. AgentFlow includes the operational layer most teams spend 6-12 months building themselves:

**Security and isolation**

- **JWT authentication** with tenant isolation
- **Database-per-tenant** architecture on Aurora/PostgreSQL
- **Human-in-the-loop approvals** — gate sensitive tool executions with user confirmation

**Reliability**

- **Cooperative cancellation** — cancel any running execution without corrupting state
- **Conversation memory management** — intelligent pruning with LLM summarization
- **Background workers** — async batch processing, scheduled jobs, stale call cleanup
- **Health probes** — `/health` (liveness) and `/ready` (readiness with DB check)

**Observability**

- **Structured SSE streaming** with call hierarchies and sequence-ordered events
- **Full execution traces** — every agent delegation, tool call, and result is tracked
- **Context window metrics** — token usage, model, and cost data on every request

## Deploy anywhere. Own everything.

AgentFlow ships as a self-contained system — not a SaaS dependency, not a vendor lock-in. Install it on AWS, GCP, Azure, or your own hardware. Fork it, extend it, white-label it. Your agents, your data, your infrastructure.

Every layer is replaceable: swap the model provider, plug in a different vector store, add your own tools without touching the core. The orchestration layer, the RAG pipeline, the streaming engine — you own the source, you control the roadmap.

Most agent platforms charge you to use their harness. You're renting infrastructure you can't inspect, can't modify, and can't take with you. AgentFlow is the alternative: a production-grade harness you install once and own outright.

## Platform capabilities

  **[Python SDK](../sdk/overview)** — Async-first SDK with Agent, Tool, KnowledgeBase, Skill, and Conversation classes

  **[REST API](../api-reference/overview)** — Full REST + SSE API with OpenAPI spec and interactive documentation

  **[Knowledge Bases](../concepts/knowledge-bases)** — Document processing, vector storage, hybrid search with configurable retrieval

  **[Artifacts](../concepts/artifacts)** — Structured, interactive outputs — email drafts, meeting invites, CRM tables, tasks

  **[Tool Registry](../concepts/tools)** — Composable tool system with approval gates, result caching, and shared instances

  **[Streaming](../concepts/streaming)** — Real-time SSE with call hierarchies, sequencing, and cooperative cancellation

  **[Approvals](../concepts/approvals)** — Human-in-the-loop approval workflows with audit trail and bulk operations

  **[Batch Processing](../concepts/batch-processing)** — Bulk classification, extraction, summarization, and enrichment at scale

  **[Multi-Model](../concepts/models)** — 100+ providers via LiteLLM — with vision, reasoning controls, and BYO API keys

  **[Personalization](../concepts/personalization)** — Per-user model selection, tone, custom instructions, and adaptive memory

  **[Prompt System](../concepts/prompt-system)** — Modular prompt blocks with per-user config, preview, and validation

  **[Context Blocks](../concepts/context-blocks)** — Live CRM, tasks, memory, and org context injected into agent prompts automatically

  **[Skills](../concepts/skills)** — Curated operational playbooks that teach agents domain-specific workflows

  **[Activity Timeline](../concepts/activity)** — Unified email + meeting timeline for CRM accounts and contacts

  **[Voice](../api-reference/overview#voice-vapi)** — Voice channel integration with real-time transcripts and post-call reports

## Next steps

  **[Quickstart](../quickstart)** — Send your first message to an agent in under 5 minutes

  **[Architecture](../architecture)** — Understand the multi-agent orchestration model
{ .card }