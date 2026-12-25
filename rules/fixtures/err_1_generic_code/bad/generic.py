from fastapi import HTTPException

from agentflow_core.app.api_errors import ApiError, default_error_code
from agentflow_core.error_codes import ErrorCode


def missing(status: int) -> None:
    raise HTTPException(404, "missing")  # expect: ERR-1/generic-code
    raise ApiError(404, ErrorCode.NOT_FOUND, "missing")  # expect: ERR-1/generic-code
    raise ApiError(status, default_error_code(status), "missing")  # expect: ERR-1/generic-code
    raise ApiError(status_code=409, code=ErrorCode.CONFLICT, message="taken")  # expect: ERR-1/generic-code
