"""AgentFlow Python SDK.

Single namespaced root client (`AgentFlow` / `AsyncAgentFlow`) for the
AgentFlow tenant API. One client = one tenant = one principal.

Quickstart:

```python
from agentflow import AgentFlow

client = AgentFlow.from_profile("local")
agent_id = {a.name: a.id for a in client.agents.list()}["MainAgent"]
result = client.agents.run(agent=agent_id, message="hi")
print(result.text)
```

Async mirror:

```python
from agentflow import AsyncAgentFlow

async with AsyncAgentFlow.from_profile("local") as client:
    agent_id = {a.name: a.id for a in await client.agents.list()}["MainAgent"]
    result = await client.agents.run(agent=agent_id, message="hi")
    print(result.text)
```

Auth modes (`UserBearer`, `M2MClientCredentials`, `DevBypass`) are all
constructed implicitly from the kwargs you pass to `AgentFlow(...)`. Profiles
in `~/.agentflow/credentials.toml` are managed by the `agentflow` CLI.

Hosted docs live at https://docs.useagentflow.co.
"""

from agentflow import errors, events, models
from agentflow._auth import (
    AuthStrategy,
    DevBypass,
    M2MClientCredentials,
    Profile,
    UserBearer,
    load_profile,
)
from agentflow._client import AgentFlow, AsyncAgentFlow
from agentflow.conversations import AsyncConversation
from agentflow.runs import (
    Allow,
    Block,
    Decision,
    Hook,
    HookContext,
    HookName,
    RunOptions,
)

__version__ = "0.2.0"

__all__ = [
    "AgentFlow",
    "Allow",
    "AsyncAgentFlow",
    "AsyncConversation",
    "AuthStrategy",
    "Block",
    "Decision",
    "DevBypass",
    "Hook",
    "HookContext",
    "HookName",
    "M2MClientCredentials",
    "Profile",
    "RunOptions",
    "UserBearer",
    "errors",
    "events",
    "load_profile",
    "models",
    "__version__",
]
