# MCP request errors

A completed `tools/call` result with `isError=true` is a server-declared tool
failure, distinct from an authentication or transport failure. The model receives
`MCP_TOOL_ERROR` with redacted text content and `untrusted_external` provenance.
Binary content, metadata and arbitrary structured error objects are not copied
into the error message. A failure result is not validated against the successful
result schema. A subsequent corrected call follows the ordinary authorization and
approval path; the failed call is not automatically retried.

The shared request deadline also covers resource listings and reads. Its expiration
and HTTP-client timeout exceptions produce `MCP_TIMEOUT` with the fixed message
`MCP server request timed out`, without including resource contents, URI, arguments
or transport exception text in that message. Existing structured request diagnostics
retain their normal redaction contract. Cancellation of a caller still propagates;
a timed-out operation is cancelled. Concrete HTTP status failures preserve their
existing credential/reauthorization handling, including grouped SDK exceptions.

The error-result integration adds no retries or approval changes. All imported
tools already require approval by default. A server claiming read-only behavior
does not disable approval or override an administrator’s explicit choice.

The two named PostgreSQL tests in `test_mcp_resource_tools.py` cover a real SDK
server's declared failure followed by a corrected successful call, and resource
list/read cancellation at the shared deadline. The existing grouped-error and OAuth
401 tests protect transport-timeout sanitization and credential handling. Replacing
the declared-failure type with the generic client error makes the wire regression
fail on its public error type.

## Request-scoped progress

Imported MCP tools opt into SDK progress callbacks when dispatching `tools/call`.
The SDK chooses a unique request token and removes its callback at completion or
cancellation. Valid increasing notifications become normal `tool_progress`
deltas, with a fixed phase and redacted, explicitly untrusted remote status.
Progress does not become the terminal tool result or bypass output validation,
authorization, approval, timeout or cancellation. Servers may omit it entirely.

A one-slot pending queue coalesces remote updates; timeline emission uses the
existing four-second progress interval, plus the first and final pending update.
This bounds queued memory and progress persistence even for frequent updates.
Cancellation closes both the pending read and remote request task. The existing
request/session owner retains transport cleanup; no new listener service exists.

This integration uses the pinned SDK's
[2025-11-25 request-progress contract](https://modelcontextprotocol.io/specification/2025-11-25/basic/utilities/progress).
It does not implement task-augmented requests or claim full support for the newer
[2026-07-28 tool-list subscription protocol](https://modelcontextprotocol.io/specification/2026-07-28/server/tools).
Catalog discovery/refresh remains an authorized operation. No notification can
automatically import a tool or change administrator approvals.


## Catalog notifications and annotations

The pinned SDK receives the 2025-11-25 `notifications/tools/list_changed` message.
Each reusable transport coalesces its first notification into one persisted
invalidation, then refuses reuse until the transport is replaced. Its invalidation
task belongs to that session and closes with it; the SDK receive loop does no
blocking database work. Tenant, server endpoint and bound credential identify the
catalog authority. An obsolete endpoint cannot invalidate its replacement.

For OAuth, only the bound user's projection timestamp expires. Other users keep
their projections and credentials remain active. The existing bounded projection
worker or an explicit authorized discovery refreshes it. A discovery started
before the notification cannot restore the expired projection. For non-OAuth,
imports become `needs_review`, the retained catalog is marked stale, and even an
already hydrated runtime tool refuses dispatch until explicit rediscovery.
A notification token fences catalog discoveries that started before invalidation.
Unchanged schemas return to active after rediscovery; administrator configuration
and agent assignments remain authoritative. No notification cancels an operation
already accepted by the server or automatically retries it.

Tool annotations survive discovery, stored catalog refresh and the administrative
discovery response as optional `annotations` metadata. They remain untrusted
informational hints, as required by the [MCP tool contract](https://modelcontextprotocol.io/specification/2025-11-25/server/tools).
They are excluded from the executable schema digest and do not change approval,
authorization or assignment. Existing catalogs without annotations remain readable.
The current admin client may ignore this additive metadata; no new UI policy is
implied.

## Deliberate optional capability boundary

AgentFlow advertises no client `roots`, `sampling` or `elicitation` capability.
It exports no host filesystem roots, accepts no nested server-directed model
spend, and provides no remote form/URL elicitation flow. These require explicit
client capability negotiation in the [roots](https://modelcontextprotocol.io/specification/2025-11-25/client/roots),
[sampling](https://modelcontextprotocol.io/specification/2025-11-25/client/sampling)
and [elicitation](https://modelcontextprotocol.io/specification/2025-11-25/client/elicitation)
contracts. SDK defaults reject unsupported inbound requests; no application
callback enables those features. MCP OAuth connection handoff remains its separate
existing credential flow.

Remote [prompt templates](https://modelcontextprotocol.io/specification/2025-11-25/server/prompts)
are also unsupported: AgentFlow does not list, fetch, import or automatically inject
them into its prompt-block system. The existing harness has no user-selected MCP
prompt flow. A server advertising prompts does not make those templates part of
the agent's instructions. Resource lists and reads are live requests, with no
persistent resource-content cache or subscription claim to invalidate. Tool errors,
progress, paginated tools/resources and tool-list invalidation are the supported
surface; this is not a claim of complete MCP protocol coverage.
