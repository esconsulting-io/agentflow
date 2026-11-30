"""Expected API failures and the common correlated HTTP error envelope."""

from __future__ import annotations

import json
from typing import Any

from fastapi import Request, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, JsonValue


def error_request_id(request: Request) -> str:
    # The server error handler runs after the tracing context has unwound.
    return getattr(request.state, "request_id", None) or request.headers.get("X-Request-ID") or "unknown"


class _ApiErrorData(BaseModel):
    """Validated expected failure data, before an HTTP request supplies correlation."""

    code: str = Field(description="Stable snake_case error code clients branch on.")
    message: str = Field(description="One human-readable sentence.")
    details: dict[str, JsonValue] | None = Field(description="Structured context for the error, when any.")


class ApiErrorBody(_ApiErrorData):
    """The HTTP error returned after correlating the failure with its request."""

    request_id: str = Field(description="Request correlation ID, also returned in X-Request-ID.")
    retryable: bool | None = Field(default=None, strict=True, description="Whether retrying may succeed.")
    retry_after_seconds: int | None = Field(default=None, ge=0, description="Retry delay when provided by the server.")


def api_error_content(
    *,
    code: str,
    message: str,
    request_id: str,
    details: dict[str, JsonValue] | None = None,
    retryable: bool | None = None,
    retry_after_seconds: int | None = None,
) -> dict[str, Any]:
    """The common HTTP envelope; optional retry metadata is omitted when unknown."""
    body = ApiErrorBody(
        code=code,
        message=message,
        details=details,
        request_id=request_id,
        retryable=retryable,
        retry_after_seconds=retry_after_seconds,
    )
    content = body.model_dump(mode="json", exclude_none=True)
    content["details"] = body.details
    return content


class ApiError(Exception):
    """An expected API failure with a stable ``code``; handled by the application's one ``ApiError`` handler."""

    def __init__(self, status_code: int, code: str, message: str, details: dict[str, JsonValue] | None = None):
        super().__init__(message)
        self.status_code = status_code
        self.body = _ApiErrorData(code=code, message=message, details=details)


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
    request_id = error_request_id(request)
    return JSONResponse(
        status_code=exc.status_code,
        content=api_error_content(
            code=exc.body.code,
            message=exc.body.message,
            details=exc.body.details,
            request_id=request_id,
        ),
        headers={"X-Request-ID": request_id},
    )


async def request_validation_error_handler(request: Request, exc: Exception) -> JSONResponse:
    """Render a ``RequestValidationError`` as a 422 ``request_invalid`` ``ApiErrorBody``.

    ``details.errors`` holds one ``{loc, msg, type}`` per field error. The submitted ``input`` and pydantic's
    ``ctx``/``url`` are left out so the response never echoes request values.
    """
    if not isinstance(exc, RequestValidationError):
        raise TypeError(f"request_validation_error_handler received {type(exc).__name__}, not RequestValidationError")
    errors: list[JsonValue] = [
        {"loc": list(error["loc"]), "msg": error["msg"], "type": error["type"]} for error in exc.errors()
    ]
    request_id = error_request_id(request)
    return JSONResponse(
        status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
        content=api_error_content(
            code="request_invalid",
            message="Request validation failed.",
            details={"errors": errors},
            request_id=request_id,
        ),
        headers={"X-Request-ID": request_id},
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
