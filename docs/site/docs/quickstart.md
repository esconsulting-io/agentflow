## Using the Python SDK

The AgentFlow Python SDK provides an async-first interface for interacting with agents, tools, knowledge bases, and conversations.

  **Install the SDK**

```bash
    pip install agentflow
    ```
  **Initialize the client**

```python
    import agentflow as af

    af.Client(
        endpoint="https://your-instance.agentflow.ai",
        token="your-bearer-token",
    )
    ```
  **Chat with an agent**

```python
    agent = await af.Agent.get("MainAgent")
    response = await agent.run("What meetings do I have this week?")
    print(response)
    ```

The orchestrator automatically delegates your request to the right sub-agent — in this case, `MeetingsAgent` — which uses its calendar tools to fetch and return your schedule.

### Streaming responses

For real-time UIs, stream the response as it's generated:

```python
agent = await af.Agent.get("MainAgent")

async for chunk in await agent.run(
    "Draft an email to the Acme team about the Q3 review",
    stream=True,
):
    print(chunk, end="", flush=True)
```

### Structured output

Parse agent responses directly into Pydantic models:

```python
from pydantic import BaseModel

class SentimentAnalysis(BaseModel):
    sentiment: str
    confidence: float
    reasoning: str

result = await agent.run(
    "Analyze the sentiment of this customer email: ...",
    response_model=SentimentAnalysis,
)

print(result.sentiment)    # "negative"
print(result.confidence)   # 0.87
```

---

## Using the REST API

Every SDK operation maps to a REST endpoint. You can integrate from any language.

### Discover agents

```bash
curl -H "Authorization: Bearer $TOKEN" \
  https://your-instance.agentflow.ai/agents
```

```json
[
  {
    "id": "agent_abc123",
    "name": "MainAgent",
    "description": "Primary AI assistant that coordinates with specialized sub-agents",
    "status": "active"
  }
]
```

### Send a message (non-streaming)

```bash
curl -X POST \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  https://your-instance.agentflow.ai/agent/agent_abc123/chat \
  -d '{
    "message": "What open opportunities do we have with Acme Corp?",
    "conversation_id": "conv_001",
    "message_id": "msg_001",
    "stream": false
  }'
```

The response contains structured events showing the full execution trace — delegation to `RecordsAgent`, CRM tool calls, and the final answer:

```json
{
  "events": [
    { "type": "start", "call_id": "call_1", "content": { "name": "MainAgent" } },
    { "type": "start", "call_id": "call_2", "parent_call_id": "call_1", "content": { "name": "RecordsAgent" } },
    { "type": "start", "call_id": "call_3", "parent_call_id": "call_2", "content": { "name": "query_opportunities" } },
    { "type": "end", "call_id": "call_3", "content": { "result": [ "..." ] } },
    { "type": "content", "call_id": "call_2", "content": "Acme Corp has 3 open opportunities..." },
    { "type": "end", "call_id": "call_1" }
  ]
}
```

### Stream a response (SSE)

```bash
curl -N -X POST \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  https://your-instance.agentflow.ai/agent/agent_abc123/chat \
  -d '{
    "message": "Research recent news about Acme Corp",
    "conversation_id": "conv_002",
    "message_id": "msg_002",
    "stream": true
  }'
```

```
data: {"type":"start","call_id":"call_1","content":{"name":"MainAgent"},"seq":0}
data: {"type":"start","call_id":"call_2","parent_call_id":"call_1","content":{"name":"ResearchAgent"},"seq":1}
data: {"type":"content","call_id":"call_2","content":"Based on recent news...","seq":5}
data: {"type":"end","call_id":"call_1","seq":12}
```

### Interactive API docs

When the server is running, full interactive documentation is available:

- **Swagger UI**: `GET /docs`
- **ReDoc**: `GET /redoc`
- **OpenAPI spec**: `GET /openapi.json`

## Next steps

  **[Architecture](../architecture)** — Understand how multi-agent orchestration works

  **[SDK Reference](../sdk/overview)** — Full Python SDK documentation
{ .card }