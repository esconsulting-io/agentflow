# Conversation access errors

`framework.services.access_control_service` raises `ConversationAccessDenied`
when an identified actor lacks the required tenant-local grant or upload authority.
Missing and inaccessible conversations deliberately produce the same fixed message.
Validation errors and database failures propagate separately. The guard preserves
canonical partition selection, access level and caller-owned transaction forwarding.

Framework consumers use the domain error directly. Attachment tools translate it
to their existing nonretryable `NOT_FOUND` result without probing storage. The chat
error classifier retains the former HTTP 404 category, `not_found`, for standalone
execution and persisted failure information. Lab workers retain their existing
terminal failure path.

HTTP callers use `app.conversation_access`, which delegates to the same guard and
translates only this denial to HTTP 404, `Conversation not found`. Existing route
handling remains intact, including universal upload's HTTP 400
`conversation_id not found: <id>` and agent-scoped upload's 404. A single ASGI
handler also maps denials raised deeper inside framework transactions to the same
structured not-found envelope. Chat admission performs its existing cleanup before
mapping a nested denial; it does not turn the denial into an internal-error 500.

Named checks cover domain denial/allowed access, structured main-app HTTP response,
sibling partition denial, real `Tool.run` missing-versus-private attachment behavior
with no storage read, and viewer upload refusal followed by authorized editor upload.
These changes add no database reads, schema or deployed configuration.

## Remaining service boundaries

The agent catalog, Lab intake, Teams identity and Teams settings also raise the
shared `DomainOperationError`, using closed semantic failure reasons. The app owns
the status mapping and thin adapters for places where existing HTTP code catches a
failure before ASGI serialization. Framework workers call the original services.
No HTTP status property or FastAPI exception crosses these domain boundaries.

The error-info variant retains its reason across durable replay, so missing,
forbidden, capacity and unavailable outcomes do not become generic internal errors
when later projected. Known malformed inputs and configuration conflicts classify
as nonretryable validation failures; capacity and authority outages remain
retryable. Public status/message contracts remain 400/403/404/409/422/429/503 as
before, including no invented Retry-After header.

Additional named checks exercise Lab conflicting intake/capacity without claiming,
real catalog 400/404 responses, verified-profile matching, HTTP 503 from a synthetic
profile-authority outage, and real PostgreSQL Teams refusal/valid-save/identity
preservation/disabled-bot behavior. Restricted enrollment remains forbidden, and
failed writes leave no user link or changed connection identity.

A current AST inventory finds only one framework `HTTPException` raise:
`framework/streaming/capacity.py`, the deliberate HTTP SSE capacity adapter including
Retry-After. Other FastAPI imports are transport objects rather than domain raises:
route/response registration in `framework/extensions/api_routes.py`, router types
in `framework/extensions/contributions.py`, `StreamingResponse` in
`framework/streaming/response.py`, `UploadFile` in
`framework/knowledge/upload_staging.py`, and `jsonable_encoder` in
`framework/services/runtime_session_service.py`. This does not claim the complete
framework import graph is independent of FastAPI.
