"""HTTP policy for transport-independent operation failures."""

from collections.abc import Awaitable, Callable
from functools import wraps
from typing import ParamSpec, TypeVar

from agentflow_core.app.api_errors import ApiError
from agentflow_core.domain_errors import DomainFailureReason, DomainOperationError
from agentflow_core.error_codes import ErrorCode

_DOMAIN_HTTP_ERRORS: dict[DomainFailureReason, tuple[int, ErrorCode]] = {
    "invalid_request": (400, ErrorCode.DOMAIN_INVALID_REQUEST),
    "access_denied": (403, ErrorCode.DOMAIN_ACCESS_DENIED),
    "not_found": (404, ErrorCode.DOMAIN_NOT_FOUND),
    "conflict": (409, ErrorCode.DOMAIN_CONFLICT),
    "validation": (422, ErrorCode.DOMAIN_VALIDATION),
    "capacity": (429, ErrorCode.DOMAIN_CAPACITY),
    "unavailable": (503, ErrorCode.DOMAIN_UNAVAILABLE),
}


def domain_http_exception(exc: DomainOperationError) -> ApiError:
    status_code, code = _DOMAIN_HTTP_ERRORS[exc.reason]
    return ApiError(status_code, code, str(exc))


_P = ParamSpec("_P")
_Result = TypeVar("_Result")


def http_domain_boundary(operation: Callable[_P, Awaitable[_Result]]) -> Callable[_P, Awaitable[_Result]]:
    """Keep expected domain errors HTTP-shaped for existing app-level catches."""

    @wraps(operation)
    async def call(*args: _P.args, **kwargs: _P.kwargs) -> _Result:
        try:
            return await operation(*args, **kwargs)
        except DomainOperationError as exc:
            raise domain_http_exception(exc) from exc

    return call
