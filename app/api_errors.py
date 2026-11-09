"""The one API error type: raise ``ApiError`` and ``app/asgi.py`` renders ``{"code", "message", "details"}``."""

from __future__ import annotations

from fastapi import Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, JsonValue


class ApiErrorBody(BaseModel):
    """Error response body for routes on the API standard."""

    code: str = Field(description="Stable snake_case error code clients branch on.")
    message: str = Field(description="One human-readable sentence.")
    details: dict[str, JsonValue] | None = Field(description="Structured context for the error, when any.")


class ApiError(Exception):
    """An expected API failure with a stable ``code``; handled by the application's one ``ApiError`` handler."""

    def __init__(self, status_code: int, code: str, message: str, details: dict[str, JsonValue] | None = None):
        super().__init__(message)
        self.status_code = status_code
        self.body = ApiErrorBody(code=code, message=message, details=details)


def api_error_responses(*status_codes: int) -> dict[int | str, dict[str, object]]:
    """OpenAPI ``responses`` entries declaring ``ApiErrorBody`` for each status a route raises."""
    return {status_code: {"model": ApiErrorBody} for status_code in status_codes}


async def api_error_handler(_request: Request, exc: Exception) -> JSONResponse:
    """Render an ``ApiError`` as its status code and ``ApiErrorBody``.

    Registered once on the application in ``app/asgi.py``. Handled exceptions run inside ``CORSMiddleware``,
    so the response carries CORS headers without extra work here.
    """
    if not isinstance(exc, ApiError):
        raise TypeError(f"api_error_handler received {type(exc).__name__}, not ApiError")
    return JSONResponse(status_code=exc.status_code, content=exc.body.model_dump(mode="json"))
