# path: framework/services/thing_service.py
from fastapi import HTTPException

from app.api_errors import ApiError
from framework.error_codes import ErrorCode


def load(thing_id: str) -> None:
    raise HTTPException(503, "busy")  # expect: ERR-3/http-error-below-app


def find(thing_id: str) -> None:
    raise ApiError(404, ErrorCode.NOT_FOUND, "missing")  # expect: ERR-3/http-error-below-app
