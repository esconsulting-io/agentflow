# agentflow

Official Python SDK for the [AgentFlow](https://docs.useagentflow.co) tenant API.

One client = one tenant = one principal. Sync and async clients share the same
namespaced resource hierarchy (`client.agents`, `client.conversations`,
`client.tools`, `client.knowledge_bases`, ...).

## Install

```bash
uv add agentflow
uv add "agentflow[cli]"

# Or, with pip:
pip install agentflow
pip install "agentflow[cli]"
```

## Authenticate

```bash
agentflow login --endpoint https://api.useagentflow.co --profile prod
```

Login writes `~/.agentflow/credentials.toml`. Pick your auth mode:

- `--method device`  Auth0 device-code flow (browser).
- `--method m2m`     Auth0 client-credentials grant (machines / CI).
- `--method dev`     No auth header (local servers only: `DEV_AUTH_BYPASS=true` plus a tenant DB).

You can also construct a client explicitly:

```python
from agentflow import AgentFlow, M2MClientCredentials

client = AgentFlow(
    endpoint="https://api.useagentflow.co",
    strategy=M2MClientCredentials(
        client_id="...",
        client_secret="...",
        tenant="acme",
        on_behalf_of="svc-bot",
    ),
)
```

## Quickstart

Agent calls take an agent UUID (matches the server's
`/api/v1/agent/{agent_id}/...` contract). Discover the id once and reuse it.

```python
from agentflow import AgentFlow

with AgentFlow.from_profile("prod") as client:
    agent_id = {a.name: a.id for a in client.agents.list()}["MainAgent"]
    result = client.agents.run(agent=agent_id, message="2 + 2?")
    print(result.text)
```

Async mirror:

```python
import asyncio
from agentflow import AsyncAgentFlow

async def main():
    async with AsyncAgentFlow.from_profile("prod") as client:
        agent_id = {a.name: a.id for a in await client.agents.list()}["MainAgent"]
        result = await client.agents.run(agent=agent_id, message="2 + 2?")
        print(result.text)

asyncio.run(main())
```

## Streaming + multi-turn

```python
from agentflow import AgentFlow
from agentflow.events import TextDelta, ToolCallStarted

with AgentFlow.from_profile("prod") as client:
    agent_id = {a.name: a.id for a in client.agents.list()}["MainAgent"]
    conv = client.conversations.create(agent=agent_id)
    for event in conv.stream("What's the weather in Paris?"):
        if isinstance(event, TextDelta):
            print(event.text, end="", flush=True)
        elif isinstance(event, ToolCallStarted):
            print(f"\n→ {event.name}({event.arguments})")
```

The conversation keeps `conversation_id`, `message_id`, and the local message
history for you. Send another turn with `conv.send(...)`.

## Hooks

```python
from agentflow import AgentFlow, Block, RunOptions
from agentflow.events import ToolCallStarted

async def block_send_email(ctx):
    if isinstance(ctx.event, ToolCallStarted) and ctx.event.name == "send_email":
        return Block(reason="emails disabled")

options = RunOptions(hooks={"PreToolUse": [block_send_email]})

with AgentFlow.from_profile("prod") as client:
    agent_id = {a.name: a.id for a in client.agents.list()}["MainAgent"]
    client.agents.run(agent=agent_id, message="...", options=options)
```

## Errors

Every failure is a typed subclass of `agentflow.errors.AgentFlowError`:
`AuthenticationError`, `PermissionDeniedError`, `NotFoundError`,
`RateLimitError`, `ServerError`. Transient failures (408, 429, 5xx, network
errors) retry with exponential backoff out of the box. Tune via
`AgentFlow(..., max_retries=5)` or `client.with_options(max_retries=0)`.

## CLI

```bash
agentflow agents list                       # discover agent UUIDs
agentflow chat <agent-uuid> --profile prod
agentflow conversations list --agent <agent-uuid>
agentflow approvals list
agentflow approvals respond <id> --decide approve
```

## Examples

Six runnable examples live in [`examples/`](../examples). Full reference at
[docs.useagentflow.co](https://docs.useagentflow.co).
