# Runtime Context and Tool Policy Regression Audit

Date: 2026-07-30

## Scope and standard

This audit covers datetime context, tool-approval ownership, generated-tool authoring, nested approval projection,
MCP/custom-tool hydration, and current-conversation links.

Each retained regression names an escaped production failure and observes it at the owning boundary: the LLM request,
HTTP response, emitted event, protected side-effect seam, persisted interaction call, or resource-access check. Tests
that only asserted private helpers, constructor state, source text, OpenAPI layout, or mock choreography were removed.
New regressions were also checked by deliberately breaking their production owner and confirming the expected failure.

## Regression contracts

| Production contract | Escaped failure | Evidence |
|---|---|---|
| Fresh datetime per user message | A reused agent keeps the first request's datetime. | `test_runtime_datetime_context.py` reuses one `Agent` across public `run()` calls and inspects LLM-bound messages. |
| Stable datetime within one run | A tool round-trip changes time-relative context mid-request. | The same component flow drives a real tool call and compares both model requests. |
| Default-on with opt-out | Callers must opt in, or cannot explicitly disable datetime. | Enabled runs omit `include_datetime`; a separate run supplies `False`. |
| Runtime-only datetime | Current time is persisted and becomes stale history. | The component flow verifies caller history remains free of `<datetime>`; rebuilt turns carry only `<sent_at/>`. |
| User content cannot suppress current time | Pasted datetime markup is mistaken for runtime-owned state. | A public `Agent.run()` sends a stale lookalike and requires a separate fresh runtime message. |
| Generation does not own approval | Authoring accepts or returns an approval field that is not persisted there. | The ASGI regression requires admin/scope authorization, rejects `require_approval`, and checks generated schema semantics. |
| Structured policy beats prose | Description wording enables or bypasses approval. | Agent, persisted custom-tool, and MCP flows execute native approval boundaries with contradictory descriptions. |
| Nested approvals survive projection | Quiet mode hides, duplicates, or misparents approval events. | One parameterized `Agent -> SubAgent -> Tool` flow checks quiet and verbose emitted/persisted hierarchies. |
| Descriptions remain policy-free | Tool prose becomes a second permission system. | A registry-level lint loads production discovery and scans resolved descriptions, excluding `book_class`. |
| Conversation links fail closed | Missing access or an inactive conversation still yields a usable link. | The tool verifies viewer access and active state before producing escaped formats and machine-readable access metadata. |

## What was removed

- A test-only AST interpreter for description policy, private datetime-cache and prefix-detector tests, exact OpenAPI
  snapshots, constructor-only approval tests, and per-tool word checks.
- Synthetic sub-agents that authored approval events, architecture snapshots of constructor/protocol shape, polling
  loops, fixed-duration waits, and broad background-task drains.
- Duplicate conversation-link URL cases, prompt-content choreography, ordinary dataclass construction assertions, and
  impossible missing-`started_at` history.

Coverage was kept where it protects a distinct contract: approval concurrency/cleanup, authority rechecks, encrypted
credential persistence, optimistic writes, native MCP execution, and exact history replay through tool results.

## Negative authoring evidence

| Deliberate mutation | Required failure |
|---|---|
| Reuse one stale datetime constant | Reused-agent component flow fails at the LLM request. |
| Let description prose override structured approval | Protected custom-tool execution reaches the forbidden sandbox seam. |
| Drop MCP `require_approval=False` hydration | Native MCP event sequence emits approval instead of calling the remote tool. |
| Drop the per-agent approval override | Agent flow executes without `APPROVAL_REQUIRED`. |
| Restore stale-prefix suppression | Pasted datetime prevents a fresh runtime message. |
| Remove quiet approval reparenting | Nested events retain the hidden child call ID. |
| Emit the wrong generated schema type | HTTP response contract fails on `args_schema.properties.query`. |
| Remove the conversation-link label constraint | The production tool argument model accepts padded or multiline labels. |

All mutations were reverted. This is authoring evidence, not a merge-time mutation framework.

## Remaining limits

- Component flows provide explicit empty prompt snapshots and replace unrelated timeline, metric, outbox, database, or
  remote-server dependencies. Approval interaction persistence itself is captured at
  `ExecutionService.record_interaction_event`.
- Database save/reload, process rebuild, sandbox execution after approval, and real MCP servers are covered by their
  owning suites rather than repeated in these policy tests.
- The description matcher is a lint guard and cannot interpret every natural-language statement. Executed structured
  policy tests remain authoritative.

## Merge gate

Require the focused runtime/approval/authoring/access regressions, Ruff, Pyright, and the repository CI selector. A new
or materially changed regression must have a named escaped failure and negative authoring evidence. Raw test count and
coverage percentage are not acceptance criteria.
