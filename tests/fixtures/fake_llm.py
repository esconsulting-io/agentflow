"""Shared fakes for LLM provider tests, installed at the public seams (TEST-3).

Tests that drive ``LiteLLMService`` should fake two things and nothing else:

* the provider transport: the ``litellm`` module that
  ``framework.llm.providers.litellm_transport`` dispatches through;
* tenant model and credential resolution: the ``TenantLLMService`` that
  ``framework.services.tenant_llm_service.get_tenant_llm_service`` returns
  (``fake_tenant_llm``).

Everything between those seams (message normalisation, reasoning fences,
observability spans, rate-limit admission, usage accounting) runs for real.
Don't patch ``framework.llm.litellm_service`` members to get a test running;
spans and metrics are no-ops without a tracer, and with these two fakes a
tenant-scoped call needs no database.

Make the fixture available by importing it into the tier's conftest.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal

import pytest

from framework.services import tenant_llm_service
from framework.services.tenant_llm_service import (
    ResolvedLiteLLMCredentials,
    ResolvedTenantModel,
    TenantModelPolicy,
)

FAKE_BILLING_SCOPE_ID = "billing-scope-test"
FAKE_CREDENTIAL_VERSION_ID = "credential-version-test"


def fake_credentials(
    params: dict[str, Any] | None = None,
    *,
    billing_scope_kind: Literal["platform", "byo"] = "platform",
) -> ResolvedLiteLLMCredentials:
    """Credentials as a resolved tenant would hold them, with fixture attribution."""
    return ResolvedLiteLLMCredentials(
        params=dict(params or {}),
        billing_scope_id=FAKE_BILLING_SCOPE_ID,
        credential_version_id=FAKE_CREDENTIAL_VERSION_ID,
        billing_scope_kind=billing_scope_kind,
        pricing_authorization="standard_list",
    )


@dataclass
class ResolveModelCall:
    tenant_id: str | None
    model: str | None
    kwargs: dict[str, Any]


@dataclass
class ResolveCredentialsCall:
    tenant_id: str | None
    model: str
    credential_mode: str


@dataclass
class FakeTenantLLMService:
    """In-memory stand-in for ``TenantLLMService`` model and credential resolution.

    By default the requested model is used unchanged under a platform policy,
    and credentials carry no provider parameters. Set ``model`` to simulate a
    policy remap, ``credentials`` to hand the transport tenant keys, or
    ``model_error`` / ``credentials_error`` to make resolution fail. Calls are
    recorded for assertions.
    """

    model: str | None = None
    policy_mode: Literal["platform", "byo"] = "platform"
    credentials: ResolvedLiteLLMCredentials = field(default_factory=fake_credentials)
    model_error: BaseException | None = None
    credentials_error: BaseException | None = None
    model_calls: list[ResolveModelCall] = field(default_factory=list)
    credential_calls: list[ResolveCredentialsCall] = field(default_factory=list)

    def policy(self) -> TenantModelPolicy:
        return TenantModelPolicy(
            mode=self.policy_mode,
            configured_providers=frozenset(),
            allowed_models=frozenset(),
        )

    async def resolve_model(self, tenant_id: str | None, model: str | None, **kwargs: Any) -> ResolvedTenantModel:
        self.model_calls.append(ResolveModelCall(tenant_id=tenant_id, model=model, kwargs=kwargs))
        if self.model_error is not None:
            raise self.model_error
        effective = self.model or model
        if not effective:
            raise ValueError("FakeTenantLLMService needs a requested model or a fixed `model`")
        return ResolvedTenantModel(model=effective, policy=self.policy(), was_remapped=effective != model)

    async def resolve_litellm_credentials(
        self,
        tenant_id: str | None,
        model: str,
        *,
        credential_mode: str = "active",
        provider_snapshot: Any = None,  # noqa: ARG002 - mirrors the production signature
    ) -> ResolvedLiteLLMCredentials:
        self.credential_calls.append(
            ResolveCredentialsCall(tenant_id=tenant_id, model=model, credential_mode=credential_mode)
        )
        if self.credentials_error is not None:
            raise self.credentials_error
        return self.credentials


@pytest.fixture
def fake_tenant_llm(monkeypatch: pytest.MonkeyPatch) -> FakeTenantLLMService:
    """Resolve tenant models and credentials in memory through the public accessor."""
    fake = FakeTenantLLMService()
    monkeypatch.setattr(tenant_llm_service, "get_tenant_llm_service", lambda: fake)
    return fake
