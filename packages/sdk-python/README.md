# AgentFlow Python SDK

Install the exact Core release candidate from your configured Python registry with `pip install 'agentflow==VERSION'`. The Core package exports the generated `Client` and `AsyncClient`. The previous SDK remains available during migration. Install the standalone npm CLI for the `agentflow` command.

```python
from agentflow import Client, RefreshingBearer
from agentflow.generated.models import BaseAgentRequest

auth = RefreshingBearer(
    access_token=access_token, refresh_token=refresh_token, client_id=client_id, token_url=issuer_token_url
)
with Client(base_url=endpoint, auth=auth) as client:
    chat = client.protocols.agent_execution.chat_with_agent_api_v1_agents__agent_id__chat_post
    with chat.open(agent_id=agent_id, body=BaseAgentRequest(message="Hello", message_id=message_id)) as stream:
        for event in stream:
            print(event.data.root)
```

For a fixed token pass `http_bearer=token` when constructing the client. For async streaming use `async with await chat.open(...)` and `async for`. Leaving the stream context disconnects the reader. To cancel the server run, call `client.runs.cancel_conversation_run_api_v1_runs__run_id__cancel_post(run_id=...)`.

From the repository root run `make sdk-python-test sdk-python-pack-test`. After changing the API run `make sdk-gen`. [Generated operation reference](src/agentflow/generated/client/README.md) · [Release workflow](../../docs/sdk-generation.md)
