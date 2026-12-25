# SDK 2 MCP boundary

AgentFlow pins `mcp==2.3.0`, `httpx2==2.16.0` and `httpcore2==2.16.0`.
The lockfile selects `mcp-types==2.3.0`. OAuth token/metadata HTTP calls remain on
HTTPX 1; both transport generations use the same public-address socket policy.

`McpConnection` owns an explicit SDK JSON-RPC dispatcher. It probes modern
`server/discover`, adopting the server's identity/capabilities, and uses legacy
initialize only for an explicit unsupported method/version response. Authentication,
redirect and ambiguous network failures never trigger protocol downgrade.
Modern server identity stamps are optional display metadata: absent or malformed stamps
persist as explicit null server name/version. The administrator setup probe separately
suggests the URL hostname for its editable display name. Unsupported negotiation versions
are typed protocol failures; they do not become unexplained SDK RuntimeErrors.

Raw tool-list annotation flags must be actual booleans when present; strings, numbers,
explicit null and snake-case aliases are rejected before SDK coercion. Missing flags
remain missing, and explicit false remains false, preserving digest and initial-approval
semantics. A malformed page rejects the complete discovery before catalog/import writes.

Tool calls use raw SDK `CallToolRequest`, preserving the runtime's approved argument
validation, exact definition digest, approval and output validation. They never invoke
SDK automatic schema discovery, HEADER_MISMATCH recovery, MRTR or tool execution
retry. Modern parameter headers are computed from the persisted approved input schema,
with the mandatory `Mcp-Param-` prefix. They cannot replace Authorization, Host or MCP
routing/version headers. `input_required` fails explicitly as unsupported.

Both protocols share bounded connection ownership and turn-scoped pooling. Only legacy
servers establish MCP sessions. Exactly one legacy reinitialize/retry is allowed after
an actual POST HTTP 404 on the current established session: a connection-local HTTP
response marker is carried through the SDK's error conversion for that request ID.
An untrusted JSON-RPC code/message/data object is never that marker. Modern failures,
HTTP 200 error envelopes, disconnects and uncertain write outcomes never authorize replay.
Rejected HTTP transports are retired independently of retry eligibility.

The HTTPX 2 adapter resolves and validates DNS at each socket connection, dials only
vetted numeric public addresses, retains the original hostname for TLS SNI/certificate
validation and HTTP Host, and ignores environment proxies. A response hook rejects all
redirects before the SDK's own redirect logic can follow them. The HTTPX 1 OAuth
adapter delegates the same socket policy without changing its wire stack.

Modern tool-list pages must return exact nonnegative integer `ttlMs` and a private/public
`cacheScope`; invalid hints fail before SDK normalization. Pagination takes the shortest
TTL and private scope if any page is private. OAuth observations remain per exact user
grant even when a server marks data public. `MCP_CATALOG_MAX_CACHE_SECONDS` (default
3600) caps scheduling independently of the existing authorization maximum-staleness
cutoff. Migration `0444_mcp_cache_freshness` adds nullable
`mcp_credentials.tool_projection_refresh_after`; old workers ignore it. Its downgrade
only drops the scheduling hint, retaining credentials and access rows. A zero hint is
due on the existing leased/bounded worker cadence; it adds no remote I/O at turn start.
Both OAuth and notified-catalog phases share an 840-second work deadline inside the
900-second tenant lease. Provider concurrency is capped; tenant credentials are loaded
in one query per page. Independent catalog commits retain each provider's configuration
fence and failure isolation. Cancellation closes active transports and releases only
the owned lease; unfinished notifications remain for the next poll.

Legacy tool-list notifications and modern `subscriptions/listen` both invalidate the
persisted snapshot for background reconciliation. Tool schemas stay out of per-turn
remote I/O. Modern resources use SDK snake-case DTO attributes; persisted raw results
retain canonical camel-case wire keys through `by_alias=True` serialization. Full raw
media remains available to cached retrieval and the existing native-image replay rail.

For an OAuth server a notification suspends the notified user's tools until a refresh
stores a new list. A refresh that was answering a notification is stored even when another
one arrives while it runs; the newer notification stays pending and the list is usable for
at most `UNSETTLED_TOOL_ACCESS_SECONDS` (75 seconds, fixed). Every reader applies that limit,
so it also holds when no worker runs. A poll interval longer than the limit leaves the tools
suspended until the next poll. A changed credential, another stored refresh, or a changed
server configuration still refuses the result. `agentflow_core/database/mcp_tool_access.py`
describes the stored states.

Model projection preserves the stored wrapper, protocol keys and list positions so named
and ordinal truncation selectors retrieve the intended source. Duplicate fallback text
points to structured content; binary values become same-key descriptive stubs, with pixels
on the native-image rail. Protocol-owned `_meta` is excluded before model retrieval,
including path selection, search and paging. UI annotation/icon containers retain empty
positions. Full raw storage and schema-declared business fields named `_meta` are preserved.

Server, credential and projection data are cached within a root turn. Permission is freshly observed at every
dispatch using the existing assignment guard query: safe server and grant versions evict changed snapshots in
the exact tenant/user/agent/root scope. No credentials or schemas are copied into that observation. Resource
server resolution happens inside its guard, so server disablement, disconnect, grant replacement and lost
reachability affect subsequent operations without adding a normal per-operation lookup.

The hosted server uses explicit constructor handlers and per-request context. Legacy
initialize and modern discovery expose the selected agent's identity, instructions and
scope-filtered tools. The modern server-info stamp is computed per exposed agent rather
than inheriting the SDK's first-agent cache. Explicit JSON Schema validation preserves
the SDK 1 call-input contract before dispatch. Existing prompts are preserved; no new
prompts, elicitation, Tasks or MCP Apps capability is introduced.

Verification uses actual ASGI HTTP client/server fixtures for both 2025-11-25 and
2026-07-28, public socket/TLS/proxy tests for both HTTP generations, real PostgreSQL
freshness/grant isolation, and existing approval/runtime/raw-storage/image replay tests.
No deployed-provider or production qualification is implied.

The client boundary converts only typed SDK, HTTP, DTO-validation, network and supported
protocol-policy failures. A grouped error converts only when every leaf belongs to that
set. Local TypeError/ValueError and mixed callback/transport groups propagate unchanged,
so local database/catalog bugs cannot be attributed to provider health. Malformed remote
JSON and DTOs remain normal MCP protocol failures. Connection-local rejection evidence
and the legacy retry predicate are unchanged by this error classification.

Critical review regressions also cover blocked legacy DELETE cleanup respecting capacity admission deadlines,
initial server-import convergence sharing agent/tool lock order with execution, exact-digest approval and its
audit committing atomically, and resource binary/text preservation through live and rebuilt native vision and
cached paging. Fresh-guard tests retain provider acceptance of the old token while disconnecting or replacing
the local grant, revoking its projection, or disabling the server; no second tool request may reach the provider.
