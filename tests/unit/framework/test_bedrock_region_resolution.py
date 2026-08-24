import pytest

from framework.services import tenant_llm_service
from framework.services.tenant_llm_service import resolve_effective_platform_bedrock_region

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _clear_aws_regions(monkeypatch):
    for name in ("AWS_REGION_NAME", "AWS_REGION", "AWS_DEFAULT_REGION"):
        monkeypatch.delenv(name, raising=False)


def test_platform_bedrock_region_is_explicit_and_not_sdk_derived(monkeypatch):
    monkeypatch.setenv("AWS_REGION", "us-east-2")
    monkeypatch.setattr(tenant_llm_service.config_settings, "AGENTFLOW_CONTROL_DATABASE_URL", "postgresql://control")

    assert resolve_effective_platform_bedrock_region() == "us-east-2"


def test_missing_platform_bedrock_region_fails_outside_local_before_credentials_dispatch(monkeypatch):
    monkeypatch.setattr(tenant_llm_service.config_settings, "AGENTFLOW_CONTROL_DATABASE_URL", "postgresql://control")

    with pytest.raises(RuntimeError, match="explicit Bedrock source region is required"):
        resolve_effective_platform_bedrock_region()


def test_conflicting_region_selectors_fail_closed(monkeypatch):
    monkeypatch.setenv("AWS_REGION", "us-east-1")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-west-2")

    with pytest.raises(RuntimeError, match="disagree"):
        resolve_effective_platform_bedrock_region()


def test_local_development_uses_one_visible_explicit_fallback(monkeypatch):
    monkeypatch.setattr(tenant_llm_service.config_settings, "AGENTFLOW_CONTROL_DATABASE_URL", None)
    monkeypatch.setattr(tenant_llm_service.config_settings, "local_development_features_enabled", lambda: True)

    assert resolve_effective_platform_bedrock_region() == "us-west-2"
