# HTTP error contract

Ordinary Core REST errors use `code`, `message`, `details` and `request_id` in
every environment. `details` is an object or null. Optional `retryable` and
`retry_after_seconds` are included when the adapter has that information;
retryability is not guessed solely from the HTTP status. `api_error_content` in
`app/api_errors.py` is the shared serializer for expected failures, validation,
HTTP exceptions, middleware guards and the retained cancellation conflict.

The request body correlation agrees with the single `X-Request-ID` response
header. Expected `ApiError` data remains independent of HTTP context; its handler
adds correlation when constructing the wire response. Existing body-model
construction remains supported, but actual HTTP adapters supply the request ID
explicitly. Tracing replaces duplicate request-ID headers rather than appending
a second value that clients would read as a comma-separated string.

Statuses, `Retry-After`, `Allow`, `WWW-Authenticate`, typed gate codes and protected
fields retain their existing semantics. Legacy `detail`, `error`, category and
other gate-specific top-level fields remain where current SDK/SPA consumers
still use them. The terminal-run Stop conflict retains its original top-level
`cancellation_receipt` and `detail`; it additionally has the common error core.
Structured HTTP exception detail objects are available in `details` while their
legacy `detail` representation stays intact. This is an additive migration;
removing aliases requires a coordinated consumer change.

Pydantic request validation still uses `request_invalid` and
`details.errors: [{loc, msg, type}]`. Submitted `input`, validation context and
URLs are not added to the response. Public schema references keep the existing
`ApiErrorBody` name and declare the added correlation/retry fields. SDK/SPA
contract snapshots are regenerated as a separate coordinated step; this does
not change a published package, pin, or release.

OAuth authorization-server errors, MCP protocol/challenge responses and health/
readiness probe bodies retain their owning external contracts. There is no
middleware that blindly rewrites arbitrary JSON error responses, nor a
configuration toggle selecting different REST error envelopes by environment.
SSE recovery frame schemas have their own stream contract.

Named checks cover mounted authentication/router/validation/expected failures,
protected retry and MCP reauthorization data, one real PostgreSQL/Redis terminal
Stop workflow, OAuth error preservation and current SDK/SPA error parsing. A
mutation omitting correlation fails the expected-error regression; the mounted
check also catches duplicate correlation headers. No database migration or
hosted rollout is required by this change.
