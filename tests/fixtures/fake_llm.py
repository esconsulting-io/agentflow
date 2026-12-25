"""Shared fakes for LLM provider tests, installed at the public seams (TEST-3).

Tests that drive ``LiteLLMService`` should fake two things and nothing else:

* the provider transport: the ``litellm`` module that
  ``framework.llm.providers.litellm_transport`` dispatches through;
* tenant model and credential resolution: the ``TenantLLMService`` that
  ``framework.tenant_models.tenant_llm_service.get_tenant_llm_service`` returns
  (``fake_tenant_llm``).

Everything between those seams (message normalisation, reasoning fences,
observability spans, rate-limit admission, usage accounting) runs for real.
Don't patch ``framework.llm.litellm_service`` members to get a test running;
spans and metrics are no-ops without a tracer, and with these two fakes a
tenant-scoped call needs no database. To assert on emitted metrics, record
them through the public ``MetricsClient`` seam (``recorded_metrics``); to
assert on rate-limit admission, record it in the counter Redis
(``recorded_admission``).

Make the fixture available by importing it into the tier's conftest.
"""

from __future__ import annotations

from collections.abc import Iterator
import contextlib
from dataclasses import dataclass, field
from typing import Any, Literal
from unittest.mock import patch

import pytest

from agentflow_core.llm.tenant_llm_types import ResolvedLiteLLMCredentials
from agentflow_core.llm.tenant_model_policy import TenantModelPolicy
from agentflow_core.llm.tenant_resolution import ResolvedTenantModel
from agentflow_core.observability.metrics import MetricsClient
from agentflow_core.tenant_models import tenant_llm_service
from tests.fixtures.redis_scripts import RegisteredScriptRedis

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
    configured_providers: frozenset[str] = frozenset()
    credentials: ResolvedLiteLLMCredentials = field(default_factory=fake_credentials)
    model_error: BaseException | None = None
    credentials_error: BaseException | None = None
    model_calls: list[ResolveModelCall] = field(default_factory=list)
    credential_calls: list[ResolveCredentialsCall] = field(default_factory=list)

    def policy(self) -> TenantModelPolicy:
        return TenantModelPolicy(
            mode=self.policy_mode,
            configured_providers=self.configured_providers,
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


@contextlib.contextmanager
def in_memory_tenant_llm(**fields: Any) -> Iterator[FakeTenantLLMService]:
    """``fake_tenant_llm`` as a context manager, for helpers shared by many tests."""
    fake = FakeTenantLLMService(**fields)
    with patch.object(tenant_llm_service, "get_tenant_llm_service", lambda: fake):
        yield fake


def active_fake_tenant_llm() -> FakeTenantLLMService:
    """The fake ``fake_tenant_llm`` installed, for helpers that configure it without the fixture in scope."""
    service = tenant_llm_service.get_tenant_llm_service()
    assert isinstance(service, FakeTenantLLMService), "request the fake_tenant_llm fixture"
    return service


@dataclass
class RecordedMetrics:
    """What the code under test sent through ``MetricsClient``, in order."""

    histograms: list[tuple[str, float, list[str] | None]] = field(default_factory=list)
    counters: list[tuple[str, int, list[str] | None]] = field(default_factory=list)

    def histogram(self, metric: str, value: float, tags: list[str] | None = None, **_kwargs: Any) -> None:
        self.histograms.append((metric, value, tags))

    def increment(self, metric: str, value: int = 1, tags: list[str] | None = None, **_kwargs: Any) -> None:
        self.counters.append((metric, value, tags))

    def histogram_names(self) -> list[str]:
        return [name for name, _value, _tags in self.histograms]


@pytest.fixture
def recorded_metrics(monkeypatch: pytest.MonkeyPatch) -> RecordedMetrics:
    """Record metrics in memory; LLM histograms are emitted in the background, so drain tasks before asserting."""
    recorder = RecordedMetrics()
    monkeypatch.setattr(MetricsClient, "get", classmethod(lambda _cls: recorder))
    return recorder


@dataclass(eq=False)
class RecordedAdmission(RegisteredScriptRedis):
    """In-memory rate-limit counter Redis: each admitted request reserves one key per configured limit."""

    store: dict[str, int] = field(default_factory=dict)
    reservations: list[str] = field(default_factory=list)
    error: BaseException | None = None

    async def eval(self, _script: str, _numkeys: int, key: str, _window: int) -> int:
        if self.error is not None:
            raise self.error
        self.reservations.append(key)
        self.store[key] = self.store.get(key, 0) + 1
        return self.store[key]

    async def ttl(self, _key: str) -> int:
        return 60

    async def decr(self, key: str) -> int:
        self.store[key] = self.store.get(key, 0) - 1
        return self.store[key]

    async def delete(self, key: str) -> None:
        self.store.pop(key, None)

    def tenants(self) -> list[str]:
        """The tenant of each reservation, in order (keys are ``rate_limit:llm:<scope>:<tenant>...``)."""
        return [key.split(":")[3] for key in self.reservations]


@pytest.fixture
def recorded_admission(monkeypatch: pytest.MonkeyPatch) -> Iterator[RecordedAdmission]:
    """Install an in-memory rate-limit counter Redis that records every RPM reservation."""
    recorder = RecordedAdmission()
    monkeypatch.setattr("agentflow_core.llm.counter_redis.get_llm_counter_redis", lambda: recorder)
    yield recorder
