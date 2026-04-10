# API Reference

AgentFlow exposes a comprehensive REST API with SSE streaming support. All endpoints require **Bearer token authentication** (Auth0 JWT) unless noted otherwise.

## Base URL

```
https://your-instance.agentflow.ai
```

## Authentication

Include your bearer token in the `Authorization` header:

```bash
curl -H "Authorization: Bearer YOUR_TOKEN" \
  https://your-instance.agentflow.ai/agents
```

### Machine-to-machine authentication

AgentFlow also accepts Auth0 `client_credentials` tokens for service-to-service calls.
Machine-authenticated requests must include:

- `Authorization: Bearer <M2M token>`
- `snc-tenant: <tenant-name>`
- `snc-userid: <service-principal-id>`

Tenant context for machine principals is caller-provided via `snc-tenant`.
If the token contains a tenant claim (`https://syncly.us/tenant`, `tenant`, or `syncly.tenant`),
AgentFlow enforces an exact match with the `snc-tenant` header.
If no tenant claim is present, header-based tenant routing is used by design for trusted internal callers.

## Interactive documentation

Interactive API documentation is available on every AgentFlow deployment:

| Format | URL | Description |
|---|---|---|
| **Swagger UI** | `/docs` | Interactive API explorer with try-it-out |
| **ReDoc** | `/redoc` | Clean, readable API reference |
| **OpenAPI spec** | `/openapi.json` | Machine-readable spec for code generation |

## Endpoint groups

### System

| Method | Path | Description |
|---|---|---|
| `GET` | `/` | Health check (API status) |
| `GET` | `/health` | Detailed health check (API + memory) |
| `GET` | `/ready` | Readiness probe (verifies database) |
| `GET` | `/agents/stats` | Agent registry statistics |
| `GET` | `/models` | List available LLM models with capabilities and pricing |

### Agents

| Method | Path | Description |
|---|---|---|
| `GET` | `/agents` | List all agents |
| `GET` | `/agent/{id}` | Get agent details |
| `PATCH` | `/agent/{id}/config` | Update agent configuration |
| `DELETE` | `/agent/{id}` | Delete an agent |

### Agent execution

| Method | Path | Description |
|---|---|---|
| `POST` | `/agent/{id}/chat` | Chat with an agent (streaming or non-streaming) |
| `POST` | `/agent/{id}/tools/{tool}/run` | Execute a specific tool |
| `POST` | `/agent/{id}/subagents/{sub_id}/run` | Run a sub-agent directly |
| `POST` | `/agent/context/warm` | Pre-warm context blocks |

### Sub-agents

| Method | Path | Description |
|---|---|---|
| `GET` | `/agent/{id}/subagents` | List sub-agents |
| `POST` | `/agent/{id}/subagents` | Create a sub-agent |

### Tools

| Method | Path | Description |
|---|---|---|
| `GET` | `/agent/{id}/tools` | List agent tools |
| `GET` | `/agent/{id}/tools/{tool}` | Get tool details |
| `POST` | `/agent/{id}/tools` | Register a new tool |
| `PUT` | `/agent/{id}/tools/{tool}/approval` | Configure tool approval |
| `DELETE` | `/agent/{id}/tools/{tool}` | Remove a tool |

### Capabilities

| Method | Path | Description |
|---|---|---|
| `POST` | `/agent/{id}/capability/retrieve` | Invoke retrieval capability |
| `POST` | `/agent/{id}/capability/plan` | Invoke planning capability |
| `POST` | `/agent/{id}/capability/reflect` | Invoke reflection capability |

### Prompt configuration

| Method | Path | Description |
|---|---|---|
| `GET` | `/agent/{id}/prompts/blocks` | List available prompt blocks with metadata |
| `GET` | `/agent/{id}/prompts/blocks/{block_id}` | Get block details (content, type, category) |
| `GET` | `/agent/{id}/prompts/config` | Get current prompt configuration |
| `POST` | `/agent/{id}/prompts/config` | Save prompt configuration |
| `PUT` | `/agent/{id}/prompts/config` | Update prompt configuration |
| `DELETE` | `/agent/{id}/prompts/config` | Reset to agent defaults |
| `POST` | `/agent/{id}/prompts/preview` | Preview assembled prompt |
| `POST` | `/agent/{id}/prompts/full-preview` | Preview with dynamic context (KB, attachments) |
| `POST` | `/agent/{id}/prompts/validate` | Validate a configuration |
| `POST` | `/agent/{id}/prompts/analyze` | Analyze static vs dynamic content |

Sub-agent variants available at `/agent/{id}/subagents/{sub_id}/prompts/*`.

### Context blocks

| Method | Path | Description |
|---|---|---|
| `GET` | `/agent/{id}/context/blocks` | List registered context blocks for an agent |
| `POST` | `/agent/{id}/context/blocks/build` | Build and return rendered context block content |
| `POST` | `/agent/context/warm` | Pre-warm context blocks (cache for faster first message) |

### Skills

| Method | Path | Description |
|---|---|---|
| `GET` | `/skills` | List all discovered skills |
| `GET` | `/skills/{name}` | Get skill by name (includes full playbook body) |
| `GET` | `/skills/{name}/content` | Get skill content or support file |
| `GET` | `/agent/{id}/skills` | List skills assigned to a specific agent |

### Knowledge bases

| Method | Path | Description |
|---|---|---|
| `GET` | `/api/knowledge-bases` | List all knowledge bases |
| `GET` | `/api/knowledge-bases/{id}` | Get KB details |
| `POST` | `/api/knowledge-bases` | Create a knowledge base |
| `POST` | `/api/knowledge-bases/create-from-url` | Create KB from URL |
| `POST` | `/api/knowledge-bases/{id}/search` | Search a knowledge base |
| `GET` | `/api/knowledge-bases/{id}/files` | List files in KB |
| `GET` | `/api/knowledge-bases/{id}/documents` | List documents (chunks) |
| `GET` | `/api/knowledge-bases/{id}/summary` | Get KB summary |
| `PUT` | `/api/knowledge-bases/{id}` | Update KB metadata |
| `POST` | `/api/knowledge-bases/{id}/refresh` | Re-index KB |
| `DELETE` | `/api/knowledge-bases/{id}` | Delete KB |
| `DELETE` | `/api/knowledge-bases/{id}/documents/{doc_id}` | Delete document |

### Agent-scoped knowledge bases

| Method | Path | Description |
|---|---|---|
| `GET` | `/agent/{id}/kb` | List KBs bound to agent |
| `POST` | `/agent/{id}/kb/{kb_name}/search` | Search KB through agent |

### Conversations

| Method | Path | Description |
|---|---|---|
| `GET` | `/agent/conversations` | List conversations |
| `GET` | `/agent/conversations/{id}` | Get full conversation |
| `GET` | `/agent/conversations/{id}/title` | Get conversation title |
| `PUT` | `/agent/conversations/{id}/title` | Update title |
| `POST` | `/agent/conversations/{id}/title/generate` | Generate title from content |
| `GET` | `/api/conversations/{id}/timeline` | Get execution timeline |
| `GET` | `/api/conversations/{id}/llm-format` | Export in LLM format |
| `PUT` | `/api/conversations/{id}` | Update conversation |
| `DELETE` | `/api/conversations/{id}` | Delete conversation |
| `POST` | `/agent/{id}/conversations/{conv_id}/compress` | Compress memory |

### Approvals

| Method | Path | Description |
|---|---|---|
| `GET` | `/api/approvals/pending` | List pending approvals |
| `GET` | `/api/approvals/{id}` | Get approval details |
| `POST` | `/api/approvals/{id}/respond` | Approve or deny |
| `DELETE` | `/api/approvals/{id}` | Cancel approval |
| `POST` | `/api/approvals/bulk-respond` | Bulk approve/deny |
| `GET` | `/api/approvals/tools/{tool_id}/stats` | Tool approval statistics |
| `GET` | `/api/approvals/dashboard/summary` | Dashboard summary |
| `POST` | `/api/approvals/cleanup-expired` | Clean up expired requests |

### Artifacts

| Method | Path | Description |
|---|---|---|
| `GET` | `/artifacts/types` | List registered artifact types with UI metadata |
| `GET` | `/artifacts/{artifact_id}` | Get artifact content and state |
| `GET` | `/artifacts/conversation/{conversation_id}` | List artifacts in a conversation |
| `PATCH` | `/artifacts/{artifact_id}/state` | Update artifact state (sent, scheduled, etc.) |
| `PATCH` | `/artifacts/{artifact_id}/content` | Edit artifact content inline |
| `POST` | `/artifacts/{artifact_id}/create-task` | Create a task from a draft artifact |
| `POST` | `/artifacts/{artifact_id}/schedule-meeting` | Schedule meeting via Google Calendar |
| `POST` | `/artifacts/{artifact_id}/scheduled-task` | Create/update scheduled agent task |
| `POST` | `/artifacts/{artifact_id}/scheduled-task/active` | Toggle scheduled task active/inactive |
| `DELETE` | `/artifacts/{artifact_id}/scheduled-task` | Delete scheduled task |
| `POST` | `/artifacts/{artifact_id}/interaction` | Record user interaction with artifact |

### Cancellation

| Method | Path | Description |
|---|---|---|
| `GET` | `/cancel/active-calls` | List active executions |
| `POST` | `/cancel/{call_id}` | Cancel specific execution |
| `POST` | `/cancel/all` | Cancel all executions |

### LLM

| Method | Path | Description |
|---|---|---|
| `POST` | `/api/llm/chat` | Direct LLM chat (SSE supported) |
| `POST` | `/api/llm/autocomplete` | Text autocomplete |
| `POST` | `/api/llm/recommend` | Content recommendations |

### Email

| Method | Path | Description |
|---|---|---|
| `POST` | `/api/emails/draft` | Draft an email |
| `POST` | `/api/emails/send` | Send an email |
| `GET` | `/api/emails/query` | Search emails |

### Meetings

| Method | Path | Description |
|---|---|---|
| `GET` | `/api/meetings` | List meetings |

### Tasks

| Method | Path | Description |
|---|---|---|
| `GET` | `/tasks` | List tasks |
| `POST` | `/tasks` | Create a task |

### Activity timeline

| Method | Path | Description |
|---|---|---|
| `POST` | `/api/activity/timeline` | Cross-domain communication timeline for accounts/contacts |

### Files & attachments

| Method | Path | Description |
|---|---|---|
| `POST` | `/api/attachments/upload` | Upload an attachment |
| `GET` | `/api/attachments` | List attachments |
| `POST` | `/api/s3/upload` | Upload file to S3 |
| `POST` | `/api/files` | Upload file for batch processing (CSV/JSON, up to 100MB) |

### Completions (sync)

| Method | Path | Description |
|---|---|---|
| `POST` | `/api/completions/run` | Run batch operation (up to 50 items) |
| `POST` | `/api/completions/label` | Classify items against categories |
| `POST` | `/api/completions/extract` | Extract structured data |
| `POST` | `/api/completions/summarize` | Summarize content |
| `POST` | `/api/completions/enrich` | Enrich data with computed fields |
| `POST` | `/api/completions/chat` | Direct LLM chat |
| `POST` | `/api/completions/recommend` | Content recommendations |
| `POST` | `/api/completions/autocomplete` | Text autocomplete |

### Batches (async)

| Method | Path | Description |
|---|---|---|
| `POST` | `/api/batches` | Submit async batch job |
| `GET` | `/api/batches/{batch_id}` | Get batch status and progress |
| `GET` | `/api/batches/{batch_id}/output` | Download results (JSON/JSONL/CSV) |
| `POST` | `/api/batches/{batch_id}/cancel` | Cancel a running batch |

### User settings & personalization

| Method | Path | Description |
|---|---|---|
| `GET` | `/settings` | Get merged user settings |
| `PATCH` | `/settings` | Update user settings (deep merge) |
| `POST` | `/settings/reset` | Reset to platform defaults |
| `GET` | `/settings/defaults` | Get platform default settings |

### Memory

| Method | Path | Description |
|---|---|---|
| `GET` | `/memory` | Get user memory blocks |
| `PATCH` | `/memory` | Update memory |
| `DELETE` | `/memory` | Clear memory |

### Voice (Vapi)

| Method | Path | Description |
|---|---|---|
| `POST` | `/api/vapi/webhook` | Vapi webhook receiver (status, transcripts, end-of-call reports) |
| `GET` | `/api/calls/lookup/by-phone` | Look up active call by phone number |
| `GET` | `/api/calls/{vapi_call_id}` | Get live call state |
