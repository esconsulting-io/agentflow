"""Typed request user-profile contribution for configured extensions."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from framework.extensions.contracts import ExtensionContributionError
from framework.utils.single_provider import SingleProviderRegistry
from framework.utils.validation import is_exact_str


@dataclass(frozen=True, slots=True)
class RequestUserProfile:
    """Optional user attributes contributed to one request's runtime context."""

    title: str | None = None
    department: str | None = None
    is_manager: bool = False

    def __post_init__(self) -> None:
        for field_name in ("title", "department"):
            value = getattr(self, field_name)
            if value is not None and not is_exact_str(value):
                raise ValueError(f"{field_name} must be a non-empty trimmed string or None")
        if not isinstance(self.is_manager, bool):
            raise ValueError("is_manager must be a boolean")


RequestUserProfileProvider = Callable[[], Awaitable[RequestUserProfile | None]]


class RequestUserProfileProviderRegistry(SingleProviderRegistry[RequestUserProfileProvider]):
    """Process-wide owner of the optional request user-profile provider."""

    def _check(self, provider: object) -> None:
        if not callable(provider):
            raise ExtensionContributionError("request user-profile provider must be callable")

    def _duplicate_error(self) -> Exception:
        return ExtensionContributionError("request user-profile provider is already registered")


request_user_profile_provider_registry = RequestUserProfileProviderRegistry()


def register_request_user_profile_provider(provider: RequestUserProfileProvider) -> None:
    """Register the sole provider used to enrich request user context."""
    request_user_profile_provider_registry.register(provider)


__all__ = [
    "RequestUserProfile",
    "RequestUserProfileProvider",
    "RequestUserProfileProviderRegistry",
    "register_request_user_profile_provider",
    "request_user_profile_provider_registry",
]
