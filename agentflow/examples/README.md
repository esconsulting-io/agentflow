# Examples

Six focused, runnable examples for the `agentflow` Python SDK. Full reference
docs live at [docs.useagentflow.co](https://docs.useagentflow.co).

## Setup

```bash
uv sync --locked
uv run agentflow login --endpoint http://localhost:8000 --method dev   # or device/m2m
```

Local `--method dev` examples require the server to run with a tenant database
and `DEV_AUTH_BYPASS=true`; the chat routes are mounted under `/api/v1/...`.
`from_profile("default")` reads `~/.agentflow/credentials.toml`; the CLI writes
that file for you.

## Index

| File | What it shows |
|---|---|
| [`01_quickstart.py`](01_quickstart.py) | Single-turn run with the sync client. |
| [`02_streaming.py`](02_streaming.py) | Typed `Event` stream from `client.agents.stream(...)`. |
| [`03_conversation.py`](03_conversation.py) | Multi-turn `Conversation` with local message history. |
| [`04_async.py`](04_async.py) | Same surface against `AsyncAgentFlow`. |
| [`05_hooks.py`](05_hooks.py) | `RunOptions` with `PreToolUse` and `OnApproval` hooks. |
| [`06_structured_output.py`](06_structured_output.py) | `response_model=` parses a Pydantic class out of the reply. |

## Run

```bash
uv run python agentflow/examples/01_quickstart.py
```
