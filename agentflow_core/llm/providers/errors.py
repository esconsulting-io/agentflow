"""Transport failures shared by native provider adapters."""

from __future__ import annotations

import sys

import httpx

from agentflow_core.utils.http_headers import parse_retry_after


class LLMProtocolError(RuntimeError):
    """Raised when provider data violates AgentFlow's LLM response channel contract."""

    def __init__(
        self,
        message: str,
        *,
        provider_error_type: str | None = None,
        provider_error_code: str | None = None,
        model: str | None = None,
    ) -> None:
        super().__init__(message)
        self.provider_error_type = provider_error_type
        self.provider_error_code = provider_error_code
        self.model = model


class ProviderTransportError(RuntimeError):
    def __init__(self, message: str, *, status_code: int | None = None, retry_after: float | None = None):
        super().__init__(message)
        self.status_code = status_code
        self.retry_after = retry_after


class ProviderRateLimitError(ProviderTransportError):
    pass


class ProviderAuthenticationError(ProviderTransportError):
    pass


class ProviderRequestError(ProviderTransportError):
    pass


class ProviderRequestNotSent(ProviderRequestError):
    """A native transport failed before it called the HTTP client's send method."""


class ProviderUnavailableError(ProviderTransportError):
    pass


class ProviderConnectionError(ProviderTransportError):
    pass


class ProviderTimeoutError(ProviderConnectionError):
    pass


class ProviderAcceptedStreamError(ProviderTransportError):
    """An accepted generation failed while reading; resending cannot be inferred safe."""


class ProviderStreamInterruptedError(ProviderAcceptedStreamError):
    """Connection failed after the provider accepted the request."""


class ProviderStreamTruncatedError(ProviderAcceptedStreamError):
    """Stream closed without a completion marker."""


class ProviderStreamGenerationError(ProviderAcceptedStreamError):
    """Provider reported an error inside an accepted stream."""


class ProviderStreamPayloadError(ProviderAcceptedStreamError):
    """An event could not be decoded."""


def sdk_transient_errors() -> tuple[type[Exception], ...]:
    """Only a loaded SDK can have raised one of its transport exceptions."""
    if "litellm.exceptions" not in sys.modules:
        return ()
    from litellm.exceptions import (  # noqa: PLC0415  # LAYER-1[optional-sdk]: load LiteLLM only for SDK requests or errors
        APIConnectionError,
        InternalServerError,
        RateLimitError,
        ServiceUnavailableError,
        Timeout,
    )

    return RateLimitError, Timeout, APIConnectionError, ServiceUnavailableError, InternalServerError


def sdk_authentication_errors() -> tuple[type[Exception], ...]:
    """Only a loaded SDK can have raised its authentication error."""
    if "litellm.exceptions" not in sys.modules:
        return ()
    from litellm.exceptions import (  # noqa: PLC0415  # LAYER-1[optional-sdk]: load LiteLLM only for SDK requests or errors
        AuthenticationError,
    )

    return (AuthenticationError,)


def interactive_retryable_errors() -> tuple[type[Exception], ...]:
    return ProviderConnectionError, ProviderRateLimitError, ProviderUnavailableError, *sdk_transient_errors()


def sdk_refuses_retry(exc: BaseException) -> bool:
    if "litellm.exceptions" not in sys.modules:
        return False
    from litellm.exceptions import (  # noqa: PLC0415  # LAYER-1[optional-sdk]: load LiteLLM only for SDK requests or errors
        AuthenticationError,
        BadRequestError,
        BudgetExceededError,
        PermissionDeniedError,
    )

    return isinstance(exc, (AuthenticationError, BadRequestError, BudgetExceededError, PermissionDeniedError))


def raise_for_provider_status(response: httpx.Response, *, provider: str) -> None:
    """Retain HTTP rejection evidence; accepted-stream errors never call this helper."""
    try:
        response.raise_for_status()
    except httpx.HTTPStatusError as exc:
        status = response.status_code
        error_type = (
            ProviderRateLimitError
            if status == 429
            else ProviderAuthenticationError
            if status in {401, 403}
            else ProviderUnavailableError
            if status >= 500
            else ProviderRequestError
        )
        raise error_type(
            f"{provider} rejected the request with HTTP {status}",
            status_code=status,
            retry_after=parse_retry_after(response.headers.get("retry-after")),
        ) from exc


_NO_SPEND_PROVIDER_STATUSES = frozenset({400, 401, 402, 403, 404, 413, 422, 429})


def provider_rejection_proves_no_spend(error: BaseException) -> bool:
    """Return whether the provider's response status proves generation never started.

    A locally rejected request never left the transport. For sent requests,
    only the status of the HTTP response itself counts, which the transport
    raises as ``httpx.HTTPStatusError`` somewhere in the exception chain. An
    error event inside an accepted (200) stream carries the same numeric code
    but arrives after the provider took the request, and LiteLLM re-labels
    classes (an OpenAI 500 surfaces as ``BadRequestError``), so neither the
    exception class nor its ``status_code`` is evidence.
    """
    if isinstance(error, ProviderAcceptedStreamError):
        return False
    if isinstance(error, ProviderRequestNotSent):
        return True
    seen: set[int] = set()
    current: BaseException | None = error
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, httpx.HTTPStatusError):
            return current.response.status_code in _NO_SPEND_PROVIDER_STATUSES
        current = current.__cause__ or current.__context__
    return False
