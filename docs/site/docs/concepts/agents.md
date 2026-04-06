# Agents & Sub-Agents

An **agent** is an autonomous AI entity with its own system prompt, tool set, knowledge bases, and LLM configuration. Agents can be composed into hierarchies where an orchestrator delegates to specialized sub-agents.

## Agent types

### System agents

System agents are the built-in specialists that ship with AgentFlow:

| Agent | Domain | Capabilities |
|---|---|---|
| **MainAgent** | Orchestration | Routes requests to the right sub-agent; never handles domain actions directly |
| **EmailsAgent** | Email | Read, search, draft, send, reply via connected email accounts |
| **TasksAgent** | Tasks | Create, assign, track, prioritize tasks and follow-ups |
| **MeetingsAgent** | Calendar | Schedule, check availability, analyze transcripts |
| **ResearchAgent** | Research | Web search, company news, SEC filings, industry intelligence |
| **RecordsAgent** | CRM | Query and manage accounts, contacts, opportunities, pipelines |

### Dynamic sub-agents

You can create custom sub-agents at runtime via the API or SDK. Dynamic sub-agents are full agents that can have their own tools, knowledge bases, and specialized prompts:

```python
support_agent = await agent.create_sub_agent(
    name="SupportAgent",
    system_prompt="You are a customer support specialist...",
    enable_planning=True,
    enable_retrieval=True,
)
```

## Configuration

Each agent is independently configurable:

```python
agent = await af.Agent.create(
    name="AnalyticsAgent",
    system_prompt="You analyze data and produce insights...",
    enable_planning=True,      # Multi-step task decomposition
    enable_reflection=True,    # Self-evaluation of responses
    enable_retrieval=True,     # RAG from attached knowledge bases
    llm_config={
        "model": "openai/gpt-4.1",
        "temperature": 0.3,
        "max_tokens": 4000,
    },
)
```

### Capabilities

| Capability | What it does |
|---|---|
| **Planning** | Agent decomposes complex requests into multi-step plans before execution |
| **Reflection** | Agent evaluates its own response quality and can iterate |
| **Retrieval** | Agent searches attached knowledge bases for relevant context before responding |

Capabilities can also be invoked directly via the API:

```bash
POST /agent/{agent_id}/capability/retrieve
POST /agent/{agent_id}/capability/plan
POST /agent/{agent_id}/capability/reflect
```

## Agent lifecycle

### Via SDK

```python
# Create
agent = await af.Agent.create(name="MyAgent", system_prompt="...")

# Retrieve
agent = await af.Agent.get("MyAgent")        # by name
agent = await af.Agent.get("agent_abc123")    # by ID

# List all
agents = await af.Agent.list()

# Update
await agent.update(
    system_prompt="Updated instructions...",
    enable_planning=True,
)

# Delete
await agent.delete()
```

### Via REST API

```bash
# List agents
GET /agents

# Get agent details
GET /agent/{agent_id}

# Create sub-agent
POST /agent/{parent_id}/subagents

# Update agent config
PATCH /agent/{agent_id}/config

# Delete agent
DELETE /agent/{agent_id}
```

## Tool and knowledge base composition

Agents are composable building blocks. Attach tools and knowledge bases to specialize any agent:

```python
agent = await af.Agent.get("MainAgent")

# Attach a custom tool
await agent.register_tool(my_custom_function, require_approval=True)

# Attach a knowledge base
kb = await af.KnowledgeBase.get("Product Docs")
await agent.register_knowledge_base(kb)

# List what's attached
tools = await agent.list_tools()
kbs = await agent.list_knowledge_bases()
```

## Chat request parameters

The `POST /agent/{agent_id}/chat` endpoint accepts a rich set of parameters for controlling execution. Every parameter beyond `message`, `conversation_id`, and `message_id` is optional.

### Core

| Parameter | Type | Description |
|---|---|---|
| `message` | `string` | User message (required) |
| `conversation_id` | `string` | Conversation ID for multi-turn context (required) |
| `message_id` | `string` | Unique message identifier (required) |
| `stream` | `boolean` | Stream response via SSE (default: `true`) |
| `verbose` | `boolean` | Include detailed execution events in the stream (default: `false`) |

### LLM overrides

| Parameter | Type | Description |
|---|---|---|
| `model_override` | `string` | Override agent's default model (e.g., `"anthropic/claude-sonnet-4"`) |
| `temperature_override` | `float` | Override temperature (0.0–2.0) |
| `max_tokens_override` | `integer` | Override max output tokens |
| `top_p_override` | `float` | Override nucleus sampling (0.0–1.0) |
| `frequency_penalty_override` | `float` | Override frequency penalty |
| `presence_penalty_override` | `float` | Override presence penalty |
| `max_turns` | `integer` | Maximum agent turns (tool calls + responses) |

### Reasoning

| Parameter | Type | Description |
|---|---|---|
| `reasoning_effort` | `string` | Reasoning depth: `"none"`, `"minimal"`, `"low"`, `"medium"`, `"high"` |
| `reasoning_summary` | `string` | Reasoning output: `"auto"`, `"concise"`, `"detailed"` |

### Context & attachments

| Parameter | Type | Description |
|---|---|---|
| `attachment_ids` | `string[]` | File IDs from upload (triggers vision model for images) |
| `knowledge_base_ids` | `string[]` | Knowledge base IDs to search for this request |
| `context_refs` | `object[]` | @mention entity references (e.g., `[{"system":"crm","type":"account","id":"001x"}]`) |
| `image_detail` | `string` | Vision resolution: `"low"`, `"high"`, `"auto"` (default) |
| `session_context` | `object` | Client-side context (current page, selected data, route info) |
| `client_timezone` | `string` | IANA timezone for temporal awareness (e.g., `"America/New_York"`) |

### Capability overrides

| Parameter | Type | Description |
|---|---|---|
| `enable_retrieval` | `boolean` | Override agent's RAG setting for this request |
| `enable_planning` | `boolean` | Override agent's planning setting for this request |
| `enable_reflection` | `boolean` | Override agent's reflection setting for this request |
| `max_reflection_attempts` | `integer` | Override max reflection iterations |
| `selected_tools` | `string[]` | Restrict which tools the agent can use for this request |

### Example: full-featured request

```bash
POST /agent/{agent_id}/chat
{
  "message": "Analyze the Acme Corp deal and draft a follow-up email",
  "conversation_id": "conv_001",
  "message_id": "msg_042",
  "stream": true,
  "model_override": "openai/gpt-5",
  "reasoning_effort": "high",
  "knowledge_base_ids": ["kb_product_docs"],
  "context_refs": [
    { "system": "crm", "type": "account", "id": "001ABC123" }
  ],
  "enable_planning": true,
  "client_timezone": "America/New_York"
}
```

## Multi-agent orchestration

When a user sends a message, the orchestrator:

1. **Parses intent** — identifies which domain(s) the request touches
2. **Delegates** — routes to the appropriate sub-agent(s)
3. **Sequences** — for multi-part requests, delegates to each sub-agent in order
4. **Aggregates** — combines sub-agent responses into a coherent reply

The entire execution is traced via structured events with `call_id` hierarchies, so you can observe exactly which agents and tools were invoked for every request.