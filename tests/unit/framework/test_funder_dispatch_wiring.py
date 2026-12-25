from __future__ import annotations

import uuid

import pytest

from agentflow_core.llm import litellm_service as llm
from agentflow_core.llm.billing import dispatch_admission


async def test_enabled_dispatch_requires_tenant_before_any_accounting_or_provider_call(monkeypatch):
    with pytest.raises(llm.BudgetEnforcementUnavailable, match="requires a tenant"):
        await dispatch_admission.arm_provider_dispatch_accounting(
            tenant_id=None,
            model="openai/gpt-5.4-mini",
            usage_event_key=uuid.uuid4().hex,
        )
