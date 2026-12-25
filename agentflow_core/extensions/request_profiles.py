"""Typed request user-profile contribution for configured extensions."""

from __future__ import annotations

from agentflow_core.plugins.request_profiles import (
    RequestUserProfile,
    RequestUserProfileProvider,
    RequestUserProfileProviderRegistry,
    request_user_profile_provider_registry,
)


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
