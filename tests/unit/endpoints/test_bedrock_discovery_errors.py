from unittest.mock import AsyncMock

from fastapi import HTTPException
import pytest

from app.endpoints import llm
from framework.services.bedrock_llm import BedrockModelDiscoveryError
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id

pytestmark = [pytest.mark.unit, pytest.mark.fast, pytest.mark.mock_only]


def _admin_principal():
    return authenticated_principal_fixture(
        user_id=canonical_test_user_id("auth0|bedrock-admin"),
        tenant_name="tenant-a",
        token_scopes=["agentflow:admin"],
    )


@pytest.mark.asyncio
async def test_model_options_surfaces_bedrock_discovery_as_upstream_failure(monkeypatch):
    monkeypatch.setattr(
        llm,
        "_model_options_for_tenant",
        AsyncMock(side_effect=BedrockModelDiscoveryError("Bedrock discovery failed.", status_code=502)),
    )

    with pytest.raises(HTTPException) as raised:
        await llm.get_llm_model_options(current_user=_admin_principal())

    assert raised.value.status_code == 502
    assert raised.value.detail == "Bedrock discovery failed."


@pytest.mark.asyncio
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
            llm.SaveLLMConfigRequest(
                provider="bedrock",
                auth_mode="api_key",
                aws_region="us-west-2",
                api_key="test-key",
            ),
            current_user=_admin_principal(),
        )

    assert raised.value.status_code == 504
    assert raised.value.detail == "Bedrock discovery timed out."


@pytest.mark.asyncio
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
            llm.TestAPIKeyRequest(
                provider="bedrock",
                auth_mode="api_key",
                aws_region="us-west-2",
                api_key="test-key",
            ),
            current_user=_admin_principal(),
        )

    assert raised.value.status_code == 504
    assert raised.value.detail == "Bedrock discovery timed out."
