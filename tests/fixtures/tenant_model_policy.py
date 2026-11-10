"""A persisted tenant model policy stand-in for tests that exercise the real model waterfall.

Only the policy read and the provider-entitlement cache lookup are replaced; resolution,
capability checks and the waterfall order run unchanged.
"""

from __future__ import annotations

from contextvars import ContextVar
from unittest.mock import AsyncMock

import pytest

from framework.context import tool_context
from framework.services.tenant_llm_service import TenantLLMService, TenantModelPolicy


def platform_model_policy(
    *,
    enabled: set[str],
    default_model: str | None = None,
    default_reflection_model: str | None = None,
) -> TenantModelPolicy:
    return TenantModelPolicy(
        mode="platform",
        configured_providers=frozenset(),
        allowed_models=frozenset(),
        enabled_models=frozenset(enabled),
        default_model=default_model,
        default_reflection_model=default_reflection_model,
    )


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
    monkeypatch.setattr(TenantLLMService, "_require_provider_model_entitlement", AsyncMock(return_value=None))
    return get_policy
