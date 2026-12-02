# Genuine MCP 1.30 interoperability qualification

Qualified locally on December 1, 2026, at 19:01 UTC. The current integration candidate's AgentFlow client uses
`mcp==2.3.0`; a separate server process uses the existing, unchanged foreground interpreter with `mcp==1.30.0`.
The server is the installed SDK's `FastMCP`, with an echo tool and a text resource. It does not use an SDK 2
server or a simulated legacy response.

## Observed wire behavior

| JSON-RPC method | HTTP status |
| --- | --- |
| `server/discover` | 400 |
| `initialize` | 200 |
| `notifications/initialized` | 202 |
| `tools/list` | 200 |
| `tools/call` | 200 |
| `resources/list` | 200 |
| `resources/read` | 200 |

The genuine server's first response was:

```json
{"jsonrpc":"2.0","id":"server-error","error":{"code":-32600,"message":"Bad Request: Missing session ID"}}
```

The client then initialized successfully with protocol `2025-11-25` and server version `1.30.0`.
The echo call returned `echo: qualification`, with `isError: false`. Resource listing returned
`legacy://docs/hello`; reading it returned `Resource from genuine MCP 1.30`.
There was exactly one `tools/list` and one `tools/call`, with no discovery or tool listing after execution.

## Isolation and evidence

The server bound an ephemeral port on `127.0.0.1`. A qualification-only HTTPX 2 factory routed one fixed
synthetic public endpoint to that loopback port and retained the server's local Host validation. The fixture's
public-host assertion accepted only that exact endpoint. Production DNS pinning, URL validation and redirect
controls were unchanged. No external accounts were used. The subprocess was terminated and its exit observed
after all assertions; no test server remains running.

The standalone scripts, complete request/response transcript and process logs are in
`/tmp/mcp-genuine-legacy-qualification/` (`client.py`, `server.py`, `evidence.json`, `result.log`, `server.log`).
These temporary local artifacts use two independently installed interpreters and are not CI dependencies.
The client executed from the aggregate integration worktree; the server interpreter was
`/Users/justinswansburg/Syncly/Agents/agentflow/.venv/bin/python`.

Qualified client source hashes (SHA-256):

- `framework/mcp/client.py`: `555f59dad0027ac9f9562addd23ea7d74030dc75b037cbca35175e951cdce872`
- `framework/mcp/connection.py`: `0720a57e6cd5e8fb03967f0f30f5963070eb95ec13687d7cde7a66a6b3ebede2`
- `framework/mcp/session_pool.py`: `8b3fb7583d4004ca731f498060440c13694ea83be33a03bf1f247e48e7bd446e`

This qualifies local legacy interoperability. Production deployment was not exercised.
