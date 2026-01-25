# Refactor Safety Checklist (AgentFlow Server/Runtime)

This document defines **behavioral invariants** and a **minimal test matrix** to keep refactors safe.

## Behavioral invariants (must remain true)

### API surface
- Endpoint paths and request/response shapes remain stable for:
  - `/agent/{agent_id}/chat` (SSE + non-streaming behavior)
  - `/agents`, `/agents/stats`
  - `/models`
  - Tool and sub-agent endpoints under `/agent/{agent_id}/tools/*` and `/agent/{agent_id}/subagents/*`
- SSE streaming semantics remain stable:
  - `EventType` values and JSON envelope format do not change
  - Event ordering remains: `start` → `delta*` → `end` (or `error`)

### Startup/shutdown and discovery
- App startup still:
  - initializes DB-backed registry
  - imports/discovers tool modules so decorated tools register into `framework.registry.global_tool_registry`
  - hydrates persisted user tools from DB and registers them onto agents
- Capability tools (retrieval/planning/reasoning/reflection) remain available when enabled.

### Execution semantics
- Tool selection by **name and/or id** remains supported wherever it is currently accepted.
- Agent execution continues to propagate call IDs and context fields used by tools (bearer token, tenant, user).

## Minimal test matrix

### Always (after each phase)
- Run core profile:

```bash
./venv/bin/python3 tests/runners/unified_test_runner.py --profile core
```

### After tool discovery / agent tool registration changes (Phases 3–4)
- Also run integration profile:

```bash
./venv/bin/python3 tests/runners/unified_test_runner.py --profile integration
```

### After `main.py` / endpoint refactors (Phase 5)
- Also run CI-safe profile:

```bash
./venv/bin/python3 tests/runners/unified_test_runner.py --profile ci
```

## If a regression is suspected
- Rerun failed tests only:

```bash
./venv/bin/python3 tests/runners/unified_test_runner.py --failed-only
```


