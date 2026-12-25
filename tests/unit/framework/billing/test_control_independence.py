from types import SimpleNamespace

import pytest

from agentflow_core.config import settings
from agentflow_core.llm.billing.errors import ProviderBillableUsageMissingError
from agentflow_core.llm.billing.provider_usage_pricing import require_rate_card_provider_usage
from agentflow_core.llm.billing.usage_recording import require_provider_execution_accounting
from agentflow_core.llm.litellm_service import LLMUsageAccountingError


def test_missing_control_url_does_not_disable_provider_meter_validation(monkeypatch):
    monkeypatch.setattr(settings, "local_development_features_enabled", lambda: False)
    with pytest.raises(ProviderBillableUsageMissingError):
        require_rate_card_provider_usage(
            model="openai/gpt-4o",
            usage={},
            charge_plan=SimpleNamespace(rate_card=object()),
            receipt=None,
        )


def test_missing_control_url_preserves_paid_execution_requirements(monkeypatch):
    monkeypatch.setattr(settings, "local_development_features_enabled", lambda: False)
    with pytest.raises(LLMUsageAccountingError):
        require_provider_execution_accounting(enabled=False, tenant_id="contoso")
    with pytest.raises(LLMUsageAccountingError):
        require_provider_execution_accounting(enabled=True, tenant_id=None)
