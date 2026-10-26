"""Shared isolation for LLM protocol component tests.

The canonical admission manager has focused unit and PostgreSQL/Redis tests.
Protocol suites mock provider I/O and should not require local budget services.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest


@pytest.fixture(autouse=True)
def isolate_canonical_budget_gate():
    from framework.database.connection import get_current_tenant, set_current_tenant
    from framework.llm.litellm_service import capture_provider_charge_plan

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

    with (
        patch("framework.llm.litellm_service.require_provider_execution_accounting"),
        patch("framework.llm.litellm_service.capture_provider_charge_plan", side_effect=protocol_charge_plan),
        patch("framework.llm.litellm_service._prepare_provider_budget_attempt", new=AsyncMock(return_value=None)),
        patch("framework.llm.litellm_service._mark_provider_budget_attempt_started", new=AsyncMock()),
        patch("framework.llm.litellm_service.arm_provider_dispatch_accounting", new=AsyncMock(return_value=None)),
    ):
        try:
            yield
        finally:
            set_current_tenant(previous_tenant)
