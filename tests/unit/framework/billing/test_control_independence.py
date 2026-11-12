from types import SimpleNamespace

import pytest

from config import settings
from framework.llm.litellm_service import (
    LLMUsageAccountingError,
    ProviderBillableUsageMissingError,
    _require_rate_card_provider_usage,
    require_provider_execution_accounting,
)

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def test_missing_control_url_does_not_disable_provider_meter_validation(monkeypatch):
    monkeypatch.setattr(settings, "AGENTFLOW_CONTROL_DATABASE_URL", "")
    monkeypatch.setattr(settings, "local_development_features_enabled", lambda: False)
    with pytest.raises(ProviderBillableUsageMissingError):
        _require_rate_card_provider_usage(
            model="openai/gpt-4o",
            usage={},
            charge_plan=SimpleNamespace(rate_card=object()),
            receipt=None,
        )


def test_missing_control_url_preserves_paid_execution_requirements(monkeypatch):
    monkeypatch.setattr(settings, "AGENTFLOW_CONTROL_DATABASE_URL", "")
    monkeypatch.setattr(settings, "local_development_features_enabled", lambda: False)
    with pytest.raises(LLMUsageAccountingError):
        require_provider_execution_accounting(enabled=False, tenant_id="contoso")
    with pytest.raises(LLMUsageAccountingError):
        require_provider_execution_accounting(enabled=True, tenant_id=None)
