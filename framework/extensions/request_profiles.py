"""Typed request user-profile contribution for configured extensions."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
import threading

from framework.extensions.contributions import ExtensionContributionError


@dataclass(frozen=True, slots=True)
class RequestUserProfile:
    """Optional user attributes contributed to one request's runtime context."""

    title: str | None = None
    department: str | None = None
    is_manager: bool = False

    def __post_init__(self) -> None:
        for field_name in ("title", "department"):
            value = getattr(self, field_name)
            if value is not None and (not isinstance(value, str) or not value or value != value.strip()):
                raise ValueError(f"{field_name} must be a non-empty trimmed string or None")
        if not isinstance(self.is_manager, bool):
            raise ValueError("is_manager must be a boolean")


RequestUserProfileProvider = Callable[[], Awaitable[RequestUserProfile | None]]


class RequestUserProfileProviderRegistry:
    """Process-wide owner of the optional request user-profile provider."""

    def __init__(self) -> None:
        self._provider: RequestUserProfileProvider | None = None
        self._lock = threading.RLock()

    def register(self, provider: RequestUserProfileProvider) -> None:
        if not callable(provider):
            raise ExtensionContributionError("request user-profile provider must be callable")
        with self._lock:
            if self._provider is not None:
                raise ExtensionContributionError("request user-profile provider is already registered")
            self._provider = provider

    def get(self) -> RequestUserProfileProvider | None:
        with self._lock:
            return self._provider

    def snapshot(self) -> RequestUserProfileProvider | None:
        return self.get()

    def restore(self, provider: RequestUserProfileProvider | None) -> None:
        with self._lock:
            self._provider = provider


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
