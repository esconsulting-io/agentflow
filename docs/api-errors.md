# API errors

Every AgentFlow HTTP error response has one JSON shape, `ApiErrorBody`, built in one place (`app/api_errors.py`):

```json
{
  "code": "agent_not_found",
  "message": "Agent 'support' not found.",
  "details": null,
  "request_id": "6c1f0c8e-…",
  "retryable": true,
  "retry_after_seconds": 5,
  "detail": "Agent 'support' not found."
}
```

| Field | Meaning |
|-------|---------|
| `code` | Stable machine-readable code. Branch on this, never on `message`. Also sent as the `X-AgentFlow-Error-Code` header. |
| `message` | One human-readable sentence. Wording can change. |
| `details` | Structured context (`null` when there is none). For 422 request validation, `details.errors` lists `{loc, msg, type}` per field. |
| `request_id` | Correlation ID, also in `X-Request-ID`. Quote it in bug reports. |
| `retryable`, `retry_after_seconds` | Present only when the server knows. `Retry-After` is also set. |
| `detail` | **Deprecated.** A generated mirror for clients written against FastAPI's `detail`: the `message`; or, when `details` is set, an object with `code`, `error_code`, `message` and the `details` keys; or, for 422, the field-error list. It will be removed no earlier than 2027-03-31, in a release whose notes say so. Read `code`, `message` and `details` instead. |

A few older handlers (budget and rate limits, platform outages) also send `error`, `error_source`, `error_category` and
handler-specific keys at the top level. They are deprecated in the same way; `app.api_errors.LEGACY_TOP_LEVEL_FIELDS`
is the closed list.

## Error codes

Codes are registered in `framework/error_codes.py`. `ErrorCode` lists every core code with exactly one owning area and
a description; the OpenAPI document publishes the whole registry, extension codes included, as the top-level
`x-error-codes` list of `{code, owner, description}`. A code's value never changes once released.

Generic codes (`bad_request`, `authentication_required`, `permission_denied`, `not_found`, `conflict`,
`request_invalid`, `rate_limited`, `service_unavailable`, `server_error`, and `http_410` / `http_415`, the values the
`HTTPException` adapter always sent for 410 and 415) mean only what their HTTP status means. A
specific code (`agent_not_found`, `turn_in_flight`, …) is the contract to branch on.

The generic codes are **transitional** (`TRANSITIONAL_GENERIC_CODES`, and `"transitional": true` in
`x-error-codes`). Converting an `HTTPException` uses the status's generic code so the wire does not change; each raise
site should then move to a specific code. The `ERR-1/generic-code` ratchet counts raise sites with no specific code
(`HTTPException(...)` and `ApiError` with a transitional code), per file, and only lets that count shrink, so a new file
cannot add one. Handlers that render framework errors (request validation, unknown routes, the 500 fallback) use the
generic codes by design.

## Layering

Only `app/` (endpoints, middleware, exception handlers) builds HTTP errors. Services and framework code raise domain
errors (`framework/domain_errors.py` or the module's own error type), and an `app/` handler maps them to `ApiError`.
The `ERR-3/http-error-below-app` ratchet counts `ApiError` and `HTTPException` built outside `app/`.

## Raising errors

Core code raises `ApiError`:

```python
from app.api_errors import ApiError
from framework.error_codes import ErrorCode

raise ApiError(409, ErrorCode.TOOL_PERMISSION_REVIEW_REQUIRED, "Review the tool permissions before saving.")
```

`ApiError(status_code, code, message, details=None, *, headers=None, retryable=None, retry_after_seconds=None,
legacy_detail=None)`
accepts only a registered code. To add one, add a member to `ErrorCode` with its owner and description. Do not raise
`HTTPException`; the `ERR-1/HTTPException` rule blocks it. `ApiError` is an `HTTPException`
whose `detail` is the message, so code that catches `HTTPException` still sees it.

`legacy_detail` is transitional and only for raise sites converted from an `HTTPException` whose `detail` was an
object. It sets the deprecated `detail` mirror to that object verbatim, so those responses keep the exact bytes they
had; pass the same object as `details` and `legacy_detail_message(detail)` as the message (the message the adapter
derived: the object's `message`, else its `error`). New code leaves it unset and lets the mirror be generated.

Extensions define their own codes once, at import time, namespaced by their extension id, and raise them through the
public facade:

```python
from app.extension_api import ApiError, define_error_code

GREETING_UNAVAILABLE = define_error_code(
    "hello-extension", "greeting_unavailable", description="The greeting service is unavailable."
)

raise ApiError(503, GREETING_UNAVAILABLE, "The greeting service is unavailable. Try again shortly.")
```

The wire code is `hello-extension.greeting_unavailable`. Defining the same code twice raises. Extensions may also raise
core codes such as `ErrorCode.NOT_FOUND`.

## Contract tests

`tests/unit/app/test_error_envelope_contract.py` raises one exception per registered handler through the real
application and validates each body against `ApiErrorBody`, the closed list of top-level keys and the registry. A new
exception handler fails that test until it has a case.

`tests/unit/app/test_error_wire_golden.py` pins the exact wire clients parse in `tests/fixtures/error_wire/`: REST
bodies and headers (message only, with details, the `HTTPException` adapter, an unhandled exception, request
validation) and the SSE error frame. It also checks each golden against the TypeScript SDK's error parser. The API
Contract Impact workflow runs it and fails a pull request that changes the goldens without the `behaviour change`
label. Regenerate deliberately with `AGENTFLOW_UPDATE_ERROR_GOLDENS=1 uv run pytest tests/unit/app/test_error_wire_golden.py`.
