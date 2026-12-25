from unittest.mock import AsyncMock

from fastapi import HTTPException
import pytest

from agentflow_core.app.endpoints import llm, llm_config_models
from agentflow_core.llm.providers.bedrock_access import BedrockModelDiscoveryError
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id

_DISCOVERY_FAILED = (
    "Bedrock model discovery failed. Check the AWS region, credentials and model access, then try again."
)
_DISCOVERY_TIMED_OUT = "Bedrock model discovery timed out before the model list was read. Try again."


def _admin_principal():
    return authenticated_principal_fixture(
        user_id=canonical_test_user_id("auth0|bedrock-admin"),
        tenant_name="tenant-a",
        token_scopes=["agentflow:admin"],
    )


async def test_model_options_surfaces_bedrock_discovery_as_upstream_failure(monkeypatch):
    service = type(
        "TenantService",
        (),
        {
            "get_tenant_configurations": AsyncMock(return_value=[]),
            "get_tenant_bedrock_discovered_model_ids": AsyncMock(
                side_effect=BedrockModelDiscoveryError("Bedrock discovery failed.", status_code=502)
            ),
        },
    )()
    monkeypatch.setattr(llm, "get_tenant_llm_service", lambda: service)

    with pytest.raises(HTTPException) as raised:
        await llm.get_llm_model_options(current_user=_admin_principal())

    assert raised.value.status_code == 502
    assert raised.value.detail == _DISCOVERY_FAILED


async def test_unsaved_bedrock_discovery_preserves_provider_timeout_status(monkeypatch):
    service = type(
        "TenantService",
        (),
        {
            "discover_bedrock_models_from_payload": AsyncMock(
                side_effect=BedrockModelDiscoveryError("Bedrock discovery timed out.", status_code=504)
            )
        },
    )()
    monkeypatch.setattr(llm, "get_tenant_llm_service", lambda: service)

    with pytest.raises(HTTPException) as raised:
        await llm.discover_llm_model_options(
            llm_config_models.SaveLLMConfigRequest(
                provider="bedrock",
                auth_mode="api_key",
                aws_region="us-west-2",
                api_key="test-key",
            ),
            current_user=_admin_principal(),
        )

    assert raised.value.status_code == 504
    assert raised.value.detail == _DISCOVERY_TIMED_OUT


async def test_bedrock_key_test_does_not_report_upstream_timeout_as_bad_credentials(monkeypatch):
    service = type(
        "TenantService",
        (),
        {
            "discover_bedrock_models_from_payload": AsyncMock(
                side_effect=BedrockModelDiscoveryError("Bedrock discovery timed out.", status_code=504)
            )
        },
    )()
    monkeypatch.setattr(llm, "get_tenant_llm_service", lambda: service)

    with pytest.raises(HTTPException) as raised:
        await llm.test_api_key(
            llm_config_models.TestAPIKeyRequest(
                provider="bedrock",
                auth_mode="api_key",
                aws_region="us-west-2",
                api_key="test-key",
            ),
            current_user=_admin_principal(),
        )

    assert raised.value.status_code == 504
    assert raised.value.detail == _DISCOVERY_TIMED_OUT
