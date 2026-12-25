"""Expected API failures and the one HTTP error envelope every error response uses (ERR-1, ERR-2).

``ApiError(status_code, code, message, details)`` is how Core and extensions raise an expected failure. ``code`` is a
registered ``ErrorCode`` member, or a code an extension made with ``define_error_code``. Every REST error body, from
any handler or middleware, is built by ``api_error_content`` and validates against ``ApiErrorBody``.
"""

from __future__ import annotations

from collections.abc import Mapping
import json
from typing import Any

from fastapi import HTTPException, Request, status
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, JsonValue

from agentflow_core.error_codes import ErrorCode, is_registered_error_code, registered_error_codes
from agentflow_core.extension_error_codes import ExtensionErrorCode

AGENTFLOW_ERROR_CODE_HEADER = "X-AgentFlow-Error-Code"

# Top-level keys a few typed handlers still emit beside the envelope. Deprecated: new code puts this context in
# ``details``. The all-handlers contract test fails on any other key.
LEGACY_TOP_LEVEL_FIELDS = frozenset(
    {
        "error",
        "error_source",
        "error_category",
        "period_resets_at",
        "scope",
        "tenant_id",
        "user_id",
        "limit_per_minute",
        "cancellation_receipt",
    }
)


def error_request_id(request: Request) -> str:
    # The server error handler runs after the tracing context has unwound.
    return getattr(request.state, "request_id", None) or request.headers.get("X-Request-ID") or "unknown"


class ApiErrorBody(BaseModel):
    """The HTTP error body every AgentFlow error response carries."""

    model_config = ConfigDict(extra="allow")

    code: str = Field(description="Stable error code clients branch on; one of the OpenAPI `x-error-codes`.")
    message: str = Field(description="One human-readable sentence.")
    details: dict[str, JsonValue] | None = Field(description="Structured context for the error, when any.")
    request_id: str = Field(description="Request correlation ID, also returned in X-Request-ID.")
    retryable: bool | None = Field(default=None, strict=True, description="Whether retrying may succeed.")
    retry_after_seconds: int | None = Field(default=None, ge=0, description="Retry delay when provided by the server.")
    detail: str | dict[str, JsonValue] | list[JsonValue] | None = Field(
        default=None,
        deprecated=True,
        description=(
            "Deprecated mirror of `message` (or, when `details` is set, of `code`, `message` and `details`) kept "
            "for clients written against FastAPI's `detail`. Read `code`, `message` and `details` instead."
        ),
    )


def legacy_detail(code: str, message: str, details: Mapping[str, Any] | None) -> str | dict[str, Any]:
    """The generated, deprecated ``detail`` mirror: the message, or the code, message and details as one object."""
    if not details:
        return message
    return {"code": code, "error_code": code, "message": message, **details}


def legacy_detail_message(detail: object) -> str:
    """The message an ``HTTPException`` ``detail`` rendered as: the string, or a dict's ``message`` (else ``error``).

    The HTTPException adapter uses it, and so do sites converted from a dict ``detail``, so both say the same thing.
    """
    if isinstance(detail, str):
        return detail
    if isinstance(detail, list):
        return "Request validation failed"
    if isinstance(detail, dict):
        message = detail.get("message") or detail.get("error")
        if isinstance(message, str):
            return message
    return str(detail)


def api_error_content(
    *,
    code: str,
    message: str,
    request_id: str,
    details: Mapping[str, Any] | None = None,
    retryable: bool | None = None,
    retry_after_seconds: int | None = None,
    detail: Any = None,
    legacy_fields: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Build the one error envelope. Optional retry metadata is omitted when unknown.

    ``detail`` overrides the generated mirror; only the ``HTTPException`` adapter passes it, for sites that still raise
    ``HTTPException`` (ERR-1 removes them). ``legacy_fields`` must be ``LEGACY_TOP_LEVEL_FIELDS`` keys.
    """
    unknown = set(legacy_fields or ()) - LEGACY_TOP_LEVEL_FIELDS
    if unknown:
        raise ValueError(f"undeclared top-level error fields {sorted(unknown)}; put them in details")
    encoded_details = jsonable_encoder(dict(details)) if details is not None else None
    body = ApiErrorBody(
        code=code,
        message=message,
        details=encoded_details,
        request_id=request_id,
        retryable=retryable,
        retry_after_seconds=retry_after_seconds,
    )
    content: dict[str, Any] = jsonable_encoder(dict(legacy_fields or {}))
    content.update(body.model_dump(mode="json", exclude_none=True, exclude={"detail"}))
    content["details"] = body.details
    content["detail"] = jsonable_encoder(detail) if detail is not None else legacy_detail(code, message, body.details)
    return content


def api_error_response(
    request: Request,
    *,
    status_code: int,
    code: str,
    message: str,
    details: Mapping[str, Any] | None = None,
    headers: Mapping[str, str] | None = None,
    retryable: bool | None = None,
    retry_after_seconds: int | None = None,
    detail: Any = None,
    legacy_fields: Mapping[str, Any] | None = None,
) -> JSONResponse:
    """The JSON response for one error: the envelope, ``X-Request-ID`` and ``X-AgentFlow-Error-Code``."""
    request_id = error_request_id(request)
    response_headers = dict(headers or {})
    if retry_after_seconds is not None:
        response_headers.setdefault("Retry-After", str(retry_after_seconds))
    response_headers["X-Request-ID"] = request_id
    response_headers[AGENTFLOW_ERROR_CODE_HEADER] = code
    return JSONResponse(
        status_code=status_code,
        content=api_error_content(
            code=code,
            message=message,
            request_id=request_id,
            details=details,
            retryable=retryable,
            retry_after_seconds=retry_after_seconds,
            detail=detail,
            legacy_fields=legacy_fields,
        ),
        headers=response_headers,
    )


STATUS_DEFAULT_ERROR_CODES: Mapping[int, ErrorCode] = {
    400: ErrorCode.BAD_REQUEST,
    401: ErrorCode.AUTHENTICATION_REQUIRED,
    403: ErrorCode.PERMISSION_DENIED,
    404: ErrorCode.NOT_FOUND,
    405: ErrorCode.METHOD_NOT_ALLOWED,
    409: ErrorCode.CONFLICT,
    410: ErrorCode.GONE,
    413: ErrorCode.REQUEST_TOO_LARGE,
    415: ErrorCode.UNSUPPORTED_MEDIA_TYPE,
    422: ErrorCode.REQUEST_INVALID,
    429: ErrorCode.RATE_LIMITED,
    503: ErrorCode.SERVICE_UNAVAILABLE,
}


def default_error_code(status_code: int) -> ErrorCode:
    """The generic code for a status: what an error with no more specific code carries on the wire."""
    if status_code >= 500 and status_code != 503:
        return ErrorCode.SERVER_ERROR
    return STATUS_DEFAULT_ERROR_CODES.get(status_code, ErrorCode.BAD_REQUEST)


def retry_after_from_headers(headers: Mapping[str, str] | None) -> int | None:
    """Whole seconds from a ``Retry-After`` header, or None when absent or an HTTP date."""
    value = next((value for name, value in (headers or {}).items() if name.lower() == "retry-after"), None)
    return int(value) if value and value.isascii() and value.isdigit() else None


class ApiError(HTTPException):
    """An expected API failure with a registered ``code``; rendered by the application's one ``ApiError`` handler.

    It is an ``HTTPException`` whose ``detail`` is the message, so code that catches ``HTTPException`` and reads
    ``status_code``/``detail``/``headers`` keeps working.

    ``legacy_detail`` is deprecated and transitional: it sets the body's deprecated ``detail`` mirror verbatim, for a
    site converted from ``HTTPException(detail=<dict>)`` whose clients still read that dict. It goes when the mirror
    does (docs/api-errors.md); a site that moves to a specific code drops it.
    """

    def __init__(
        self,
        status_code: int,
        code: ErrorCode | ExtensionErrorCode,
        message: str,
        details: Mapping[str, JsonValue] | None = None,
        *,
        headers: Mapping[str, str] | None = None,
        retryable: bool | None = None,
        retry_after_seconds: int | None = None,
        legacy_detail: Mapping[str, JsonValue] | None = None,
    ):
        if not is_registered_error_code(code):
            raise TypeError(
                f"ApiError code {code!r} is not registered; use an ErrorCode member or define_error_code(...)"
            )
        super().__init__(status_code=status_code, detail=message, headers=dict(headers) if headers else None)
        self.code = str(code)
        self.details = dict(details) if details is not None else None
        self.retryable = retryable
        self.retry_after_seconds = (
            retry_after_seconds if retry_after_seconds is not None else retry_after_from_headers(headers)
        )
        self.legacy_detail = legacy_detail

    @property
    def message(self) -> str:
        """The authored message; the same text as ``detail``."""
        return str(self.detail)

    def __str__(self) -> str:
        return self.message


def api_error_responses(*status_codes: int) -> dict[int | str, dict[str, object]]:
    """OpenAPI ``responses`` entries declaring ``ApiErrorBody`` for each status a route raises."""
    return {status_code: {"model": ApiErrorBody} for status_code in status_codes}


async def api_error_handler(request: Request, exc: Exception) -> JSONResponse:
    """Render an ``ApiError`` as its status code and ``ApiErrorBody``.

    Registered once on the application in ``app/asgi.py``. Handled exceptions run inside ``CORSMiddleware``,
    so the response carries CORS headers without extra work here.
    """
    if not isinstance(exc, ApiError):
        raise TypeError(f"api_error_handler received {type(exc).__name__}, not ApiError")
    return api_error_response(
        request,
        status_code=exc.status_code,
        code=exc.code,
        message=exc.message,
        details=exc.details,
        headers=exc.headers,
        retryable=exc.retryable,
        retry_after_seconds=exc.retry_after_seconds,
        detail=exc.legacy_detail,
    )


async def request_validation_error_handler(request: Request, exc: Exception) -> JSONResponse:
    """Render a ``RequestValidationError`` as a 422 ``request_invalid`` ``ApiErrorBody``.

    ``details.errors`` holds one ``{loc, msg, type}`` per field error. The submitted ``input`` and pydantic's
    ``ctx``/``url`` are left out so the response never echoes request values. The deprecated ``detail`` mirror is
    that same list, FastAPI's historical 422 shape, which clients map to form fields.
    """
    if not isinstance(exc, RequestValidationError):
        raise TypeError(f"request_validation_error_handler received {type(exc).__name__}, not RequestValidationError")
    errors: list[JsonValue] = [
        {"loc": list(error["loc"]), "msg": error["msg"], "type": error["type"]} for error in exc.errors()
    ]
    return api_error_response(
        request,
        status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
        code=ErrorCode.REQUEST_INVALID,
        message="Request validation failed.",
        details={"errors": errors},
        detail=errors,
    )


_API_ERROR_BODY_REF = "#/components/schemas/ApiErrorBody"
_HTTP_VALIDATION_ERROR_REF = "#/components/schemas/HTTPValidationError"
_FASTAPI_VALIDATION_SCHEMAS = ("HTTPValidationError", "ValidationError")


def document_request_validation_errors(openapi_schema: dict[str, Any]) -> dict[str, Any]:
    """Document every operation's 422 response as ``ApiErrorBody`` in place of FastAPI's ``HTTPValidationError``.

    Removes the ``HTTPValidationError`` and ``ValidationError`` component schemas, which nothing references after.
    """
    schemas = openapi_schema["components"]["schemas"]
    if "ApiErrorBody" not in schemas:
        raise RuntimeError("OpenAPI schema has no ApiErrorBody component to document request validation errors with")
    for operations in openapi_schema["paths"].values():
        for operation in operations.values():
            response = operation.get("responses", {}).get("422")
            if response is None:
                continue
            schema = response["content"]["application/json"]["schema"]
            if schema == {"$ref": _HTTP_VALIDATION_ERROR_REF}:
                schema["$ref"] = _API_ERROR_BODY_REF
    for name in _FASTAPI_VALIDATION_SCHEMAS:
        del schemas[name]
    serialized = json.dumps(openapi_schema)
    for name in _FASTAPI_VALIDATION_SCHEMAS:
        if f'"#/components/schemas/{name}"' in serialized:
            raise RuntimeError(f"OpenAPI schema still references {name} after documenting request validation errors")
    return openapi_schema


def document_error_codes(openapi_schema: dict[str, Any]) -> dict[str, Any]:
    """Publish the error-code registry as the top-level ``x-error-codes`` list.

    Each entry is ``{code, owner, description, transitional}``; ``transitional`` marks the per-status generic codes
    that raise sites are moving off, which mean no more than their HTTP status.
    """
    openapi_schema["x-error-codes"] = [
        {
            "code": entry.code,
            "owner": entry.owner,
            "description": entry.description,
            "transitional": entry.transitional,
        }
        for entry in registered_error_codes()
    ]
    return openapi_schema
