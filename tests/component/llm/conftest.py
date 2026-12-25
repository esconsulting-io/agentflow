"""Shared isolation for LLM protocol component tests.

The canonical admission manager has focused unit and PostgreSQL/Redis tests.
Protocol suites mock provider I/O and should not require local budget services.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from tests.fixtures.fake_llm import fake_tenant_llm, recorded_admission, recorded_metrics  # noqa: F401  # TEST-3 seams


@pytest.fixture(autouse=True)
def isolate_canonical_budget_gate(monkeypatch):
    from agentflow_core.database.connection import get_current_tenant, set_current_tenant
    from agentflow_core.llm.billing.provider_charge_plan import capture_provider_charge_plan

    previous_tenant = get_current_tenant()
    set_current_tenant(None)

    async def protocol_charge_plan(**kwargs):
        # Protocol fakes have no credential store. Exercise real code pricing
        # with explicit fixture attribution; accounting boundary tests live in
        # billing unit/integration suites and do not use this fixture.
        credentials = kwargs["credentials"]
        if not getattr(credentials, "billing_scope_id", None):
            kwargs["credentials"] = SimpleNamespace(
                billing_scope_id="protocol-provider", credential_version_id="protocol-credential"
            )
        return await capture_provider_charge_plan(**kwargs)

    # Share pytest's patch owner with opt-in admission fixtures for exact teardown.
    monkeypatch.setattr("agentflow_core.llm.billing.usage_recording.require_provider_execution_accounting", MagicMock())
    monkeypatch.setattr(
        "agentflow_core.llm.billing.provider_charge_plan.capture_provider_charge_plan",
        AsyncMock(side_effect=protocol_charge_plan),
    )
    monkeypatch.setattr(
        "agentflow_core.llm.billing.dispatch_admission.arm_provider_dispatch_accounting", AsyncMock(return_value=None)
    )
    try:
        yield
    finally:
        set_current_tenant(previous_tenant)


@pytest.fixture
def short_anthropic_prompt_cache_ttl(monkeypatch):
    """Pin the short-TTL marker so ``{"type": "ephemeral"}`` assertions hold whatever the project default is."""
    from tests.fixtures.process_settings import configure_process_settings

    configure_process_settings(monkeypatch, ANTHROPIC_SYSTEM_PROMPT_CACHE_TTL="5m")
