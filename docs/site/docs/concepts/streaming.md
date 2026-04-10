# Streaming & Real-time Events

AgentFlow uses **Server-Sent Events (SSE)** to stream agent execution in real-time. Every event is structured with call hierarchy metadata, making it possible to build rich timeline UIs and trace exact execution paths.

## Event format

Every SSE event follows a consistent structure:

```json
{
  "type": "delta",
  "call_id": "call_abc123",
  "parent_call_id": "call_parent",
  "root_call_id": "call_root",
  "content": "Here are the results...",
  "timestamp": "2026-01-15T10:30:00Z",
  "seq": 5,
  "metadata": {
    "display_name": "RecordsAgent",
    "icon": "database",
    "content_type": "text"
  }
}
```

### Key fields

| Field | Purpose |
|---|---|
| `type` | Event type: `start`, `delta`, `end`, `error`, `approval_required`, `question_required` |
| `call_id` | Unique identifier for this execution unit |
| `parent_call_id` | ID of the parent execution (agent that invoked this tool/sub-agent) |
| `root_call_id` | ID of the top-level execution (always the MainAgent call) |
| `seq` | Monotonically increasing sequence number for deterministic ordering |
| `metadata` | Display hints: icon, label, display name, content type |

### Event types

| Type | When emitted |
|---|---|
| `start` | An agent or tool begins execution |
| `delta` | Incremental content chunk (streaming LLM output) |
| `content` | Complete content segment |
| `end` | Execution complete, includes final result |
| `error` | An error occurred during execution |

## Call hierarchy

Events form a tree that represents the full execution trace:

```mermaid
graph TD
    A["MainAgent — call_1"] --> B["ResearchAgent — call_2"]
    A --> E["EmailsAgent — call_5"]
    B --> C["web_search — call_3"]
    B --> D["summarize_results — call_4"]
    E --> F["draft_email — call_6"]
```

This hierarchy enables:
- **Timeline visualization** — show the user what's happening at each level
- **Cost attribution** — track token usage per agent and tool
- **Debugging** — trace exactly which tool produced which result

## Consuming streams

### Python (SDK)

```python
async for chunk in await agent.run("Research Acme Corp", stream=True):
    print(chunk, end="", flush=True)
```

### Python (httpx)

```python
async with httpx.AsyncClient() as client:
    async with client.stream(
        "POST",
        f"{base_url}/agent/{agent_id}/chat",
        json={
            "message": "Research Acme Corp",
            "conversation_id": str(uuid.uuid4()),
            "message_id": str(uuid.uuid4()),
            "stream": True,
        },
    ) as response:
        async for line in response.aiter_lines():
            if line.startswith("data: "):
                event = json.loads(line[6:])
                # delta events carry the streamed text; content is a str
                # for per-token deltas and a dict for the final wrap-up.
                if event.get("type") == "delta" and isinstance(event.get("content"), str):
                    print(event["content"], end="")
```

### JavaScript (fetch + ReadableStream)

```javascript
const response = await fetch(`/agent/${agentId}/chat`, {
  method: 'POST',
  headers: { 'Content-Type': 'application/json' },
  body: JSON.stringify({
    message: 'Research Acme Corp',
    conversation_id: crypto.randomUUID(),
    message_id: crypto.randomUUID(),
    stream: true,
  }),
});

const reader = response.body.getReader();
const decoder = new TextDecoder();

while (true) {
  const { done, value } = await reader.read();
  if (done) break;

  const lines = decoder.decode(value).split('\n');
  for (const line of lines) {
    if (line.startsWith('data: ')) {
      const event = JSON.parse(line.slice(6));
      // delta events carry the streamed text; content is a string for
      // per-token deltas and a dict for the final wrap-up.
      if (event.type === 'delta' && typeof event.content === 'string') {
        document.getElementById('output').textContent += event.content;
      }
    }
  }
}
```

## Cooperative cancellation

Any running execution can be cancelled without corrupting system state:

```bash
# List active executions
GET /cancel/active-calls
# → {"active_calls": ["call_1", "call_2"], "count": 2}

# Cancel a specific execution
POST /cancel/{call_id}
# → {"success": true, "call_id": "call_1"}

# Cancel all active executions
POST /cancel/all
# → {"cancelled_calls": ["call_1", "call_2"], "count": 2}
```

Cancellation is **cooperative** — every agent and tool checks for cancellation before processing each event. This means:

- No forceful task termination
- No corrupted state or resource leaks
- Cancellation is detected during LLM streaming, tool execution, and sub-agent calls
- Automatic cleanup and deregistration when executions complete
- Client disconnect automatically triggers cancellation (prevents wasted LLM tokens)

## Infrastructure

| Feature | Detail |
|---|---|
| **Max connections** | Configurable per replica (default: 200 concurrent SSE streams) |
| **Back-pressure** | Returns HTTP 503 when at capacity; load balancer routes to another replica |
| **Connection timeout** | 30 minutes max per SSE connection |
| **Heartbeat** | Optional periodic heartbeat events to keep connections alive |
| **Client retry** | Configurable retry timeout hint (default: 5000ms) |
| **Nginx buffering** | Disabled via `X-Accel-Buffering: no` header |