"""HTTP policy for transport-independent operation failures."""

from collections.abc import Awaitable, Callable
from functools import wraps
from typing import ParamSpec, TypeVar

from app.api_errors import ApiError, default_error_code
from framework.domain_errors import DomainFailureReason, DomainOperationError

_DOMAIN_HTTP_STATUS: dict[DomainFailureReason, int] = {
    "invalid_request": 400,
    "access_denied": 403,
    "not_found": 404,
    "conflict": 409,
    "validation": 422,
    "capacity": 429,
    "unavailable": 503,
}


def domain_http_exception(exc: DomainOperationError) -> ApiError:
    status_code = _DOMAIN_HTTP_STATUS[exc.reason]
    return ApiError(status_code, default_error_code(status_code), str(exc))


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
