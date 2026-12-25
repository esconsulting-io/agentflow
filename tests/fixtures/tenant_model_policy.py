"""A persisted tenant model policy stand-in for tests that exercise the real model waterfall.

Only the policy read and the provider-access cache lookup are replaced; resolution,
capability checks and the waterfall order run unchanged.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from typing import Any
from unittest.mock import AsyncMock

import pytest

from agentflow_core.context import tool_context
from agentflow_core.llm import tenant_resolution
from agentflow_core.llm.helper_models import AgentFlowLLMHelper
from agentflow_core.llm.model_registry import get_model_provider
from agentflow_core.llm.providers import bedrock_identity
from agentflow_core.llm.providers.secrets_manager import _PLATFORM_PROVIDER_API_KEY_ENV_NAMES, SecretsManagerService
from agentflow_core.llm.tenant_model_policy import TenantModelPolicy
from agentflow_core.tenant_models.tenant_llm_service import TenantLLMService


def platform_model_policy(
    *,
    enabled: set[str],
    default_model: str | None = None,
) -> TenantModelPolicy:
    """A platform policy whose platform credentials cover exactly the providers of ``enabled``."""
    return TenantModelPolicy(
        mode="platform",
        configured_providers=frozenset(get_model_provider(model, default="") for model in enabled),
        allowed_models=frozenset(),
        enabled_models=frozenset(enabled),
        default_model=default_model,
    )


def helper_assignments(model: str | None) -> dict[str, str | None]:
    """Every helper explicitly assigned to ``model``; ``None`` turns every helper off."""
    return {helper.value: model for helper in AgentFlowLLMHelper}


def _no_cached_provider_verdicts(resolve: Callable[..., Awaitable[Any]]) -> Callable[..., Awaitable[Any]]:
    """Answer dispatch-time (cache-only) provider access reads with "no verdict yet", as on a fresh install.

    A model then counts as reachable. Live probes, such as the model picker's, still run unchanged.
    """

    async def resolve_provider_model_access(**kwargs: Any) -> Any:
        if kwargs.get("cached_only"):
            return {}
        return await resolve(**kwargs)

    return resolve_provider_model_access


def use_tenant_model_policy(
    monkeypatch: pytest.MonkeyPatch, policy: TenantModelPolicy, *, tenant_id: str | None = None
) -> AsyncMock:
    """Serve ``policy`` as every tenant's persisted model policy and grant provider entitlement.

    ``tenant_id`` also becomes the ambient tenant that task-model resolution reads.
    """
    if tenant_id is not None:
        monkeypatch.setattr(tool_context, "current_tenant_id", ContextVar("tenant_id", default=tenant_id))
    get_policy = AsyncMock(return_value=policy)
    monkeypatch.setattr(TenantLLMService, "get_model_policy", get_policy)
    monkeypatch.setattr(
        tenant_resolution,
        "resolve_provider_model_access",
        _no_cached_provider_verdicts(tenant_resolution.resolve_provider_model_access),
    )
    return get_policy


def use_platform_provider_keys(monkeypatch: pytest.MonkeyPatch, *env_names: str) -> None:
    """Make ``env_names`` the installation's only platform provider keys.

    AWS (Secrets Manager and the default credential chain) is the one external
    dependency replaced: it holds no platform key and no Bedrock credentials.
    """
    for name in _PLATFORM_PROVIDER_API_KEY_ENV_NAMES.values():
        monkeypatch.delenv(name, raising=False)
    for name in env_names:
        assert name in _PLATFORM_PROVIDER_API_KEY_ENV_NAMES.values(), name
        monkeypatch.setenv(name, f"test-{name.lower()}")
    monkeypatch.setattr(SecretsManagerService, "get_api_key", AsyncMock(return_value=None))
    monkeypatch.setattr(bedrock_identity, "platform_aws_credentials_available", lambda _region: False)


async def clear_default_council_models(tenant: str) -> None:
    """Empty ``tenant``'s workspace default council models.

    A model-availability update may not remove a model the default council models list, so a test that narrows the
    enabled models to ones outside that list clears it first. A council or election call without ``models`` is then
    refused in that tenant.
    """
    import sqlalchemy as sa

    from agentflow_core.database.connection import get_database, tenant_context

    async with tenant_context(tenant), (await get_database()).async_session_factory() as session:
        await session.execute(sa.text("UPDATE tenant_config SET default_council_models = CAST('[]' AS jsonb)"))
        await session.commit()
