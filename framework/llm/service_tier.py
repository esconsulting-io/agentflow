"""Provider-aware service tier policy for LLM calls."""

from __future__ import annotations

from contextvars import ContextVar
import os
from typing import Literal, cast

from framework.llm.model_registry import get_model_provider
from framework.logging.enhanced_logger import get_logger

logger = get_logger()

ServiceTier = Literal["auto", "default", "flex", "priority"]

_VALID_SERVICE_TIERS: frozenset[ServiceTier] = frozenset({"auto", "default", "flex", "priority"})
# Providers that accept the ``service_tier`` request parameter. A distinct
# capability axis from ``framework.llm.utils.RESPONSE_CHAINING_PROVIDERS``
# (server-side Responses state) — the identical membership is coincidental.
_SERVICE_TIER_PROVIDERS = frozenset({"google", "openai", "xai"})
_XAI_SERVICE_TIERS = frozenset({"auto", "default", "priority"})
_LOGGED_UNSUPPORTED_SERVICE_TIER_PROVIDERS: set[str] = set()
_tenant_service_tier: ContextVar[ServiceTier | None] = ContextVar("tenant_service_tier", default=None)


def validate_service_tier(value: str | None) -> ServiceTier | None:
    """Validate a persisted tenant service tier."""
    if value is None or value == "":
        return None
    if value not in _VALID_SERVICE_TIERS:
        raise ValueError(f"Unsupported service_tier {value!r}; valid values: {sorted(_VALID_SERVICE_TIERS)}")
    return cast(ServiceTier, value)


def set_tenant_service_tier(service_tier: str | None) -> None:
    """Bind the current tenant's service tier into request context."""
    _tenant_service_tier.set(validate_service_tier(service_tier))


def clear_tenant_service_tier() -> None:
    """Clear any tenant-scoped service tier from request context."""
    _tenant_service_tier.set(None)


def _resolve_service_tier(env_var: str) -> ServiceTier | None:
    """Read and validate an AgentFlow service tier env var."""
    raw = os.environ.get(env_var)
    if raw is None or raw == "":
        return None
    if raw not in _VALID_SERVICE_TIERS:
        raise ValueError(
            f"{env_var}={raw!r} is not a supported service_tier; valid values: {sorted(_VALID_SERVICE_TIERS)}"
        )
    return cast(ServiceTier, raw)


def validate_service_tier_environment() -> None:
    """Reject an unsupported chat or background service tier in the deployment environment."""
    _resolve_service_tier("AGENTFLOW_CHAT_SERVICE_TIER")
    _resolve_service_tier("AGENTFLOW_BACKGROUND_SERVICE_TIER")


def get_chat_service_tier() -> ServiceTier | None:
    """Return the configured service tier for interactive chat calls."""
    tenant_tier = _tenant_service_tier.get()
    if tenant_tier is not None:
        return tenant_tier
    return _resolve_service_tier("AGENTFLOW_CHAT_SERVICE_TIER")


def get_background_service_tier() -> ServiceTier | None:
    """Return the configured service tier for background and capability calls."""
    tenant_tier = _tenant_service_tier.get()
    if tenant_tier is not None:
        return tenant_tier
    return _resolve_service_tier("AGENTFLOW_BACKGROUND_SERVICE_TIER")


def service_tier_for_model(service_tier: str | None, model: str) -> ServiceTier | None:
    """Return the provider-compatible service tier for a resolved model."""
    if service_tier is None:
        return None
    if service_tier not in _VALID_SERVICE_TIERS:
        raise ValueError(f"Unsupported service_tier {service_tier!r}; valid values: {sorted(_VALID_SERVICE_TIERS)}")

    provider = get_model_provider(model, default=None)
    if provider == "xai" and service_tier not in _XAI_SERVICE_TIERS:
        provider_key = f"{provider}:{service_tier}"
        if provider_key not in _LOGGED_UNSUPPORTED_SERVICE_TIER_PROVIDERS:
            logger.warning(
                f"service_tier={service_tier!r} is configured but provider {provider!r} "
                "does not support that AgentFlow tier; leaving provider default"
            )
            _LOGGED_UNSUPPORTED_SERVICE_TIER_PROVIDERS.add(provider_key)
        return None

    if provider in _SERVICE_TIER_PROVIDERS:
        return cast(ServiceTier, service_tier)

    provider_key = provider or "unknown"
    if provider_key not in _LOGGED_UNSUPPORTED_SERVICE_TIER_PROVIDERS:
        logger.warning(
            f"service_tier={service_tier!r} is configured but provider {provider_key!r} "
            "does not support AgentFlow service tiers; leaving provider default"
        )
        _LOGGED_UNSUPPORTED_SERVICE_TIER_PROVIDERS.add(provider_key)
    return None
