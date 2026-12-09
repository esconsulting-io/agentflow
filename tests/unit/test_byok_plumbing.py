"""
Unit tests for BYOK (Bring Your Own Key) tenant_id plumbing.

Covers the full chain: extract_provider utility, LiteLLM credential resolution,
key caching with TTL and invalidation,
auto-resolve tenant_id from ContextVar in LLM service methods, RuntimeError
propagation through embedder/reranker, and budget gating.

No database required -- all external dependencies are mocked.
"""

from collections import OrderedDict
import contextlib
from datetime import datetime, timezone
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock, call, patch

import pytest
from sqlalchemy.exc import IntegrityError

from framework.billing.provider_charge_plan import ProviderChargePlan
from framework.context.tool_context import clear_context, current_tenant_id
from framework.llm.utils import extract_provider
from framework.services.tenant_llm_service import ResolvedLiteLLMCredentials, _TenantModelPolicyState

_TEST_CREDENTIALS = ResolvedLiteLLMCredentials(
    billing_scope_id="billing-scope-test",
    credential_version_id="credential-version-test",
    billing_scope_kind="platform",
    pricing_authorization="scope_bound",
)


# ============================================================================
# A. extract_provider()
# ============================================================================


@contextlib.asynccontextmanager
async def _committing_begin(session):
    """Fake an owned write_scope transaction: it commits only when its block exits cleanly."""
    yield
    await session.commit()


class TestExtractProvider:
    """Verify extract_provider parses litellm model strings correctly."""

    def test_with_provider_prefix(self):
        assert extract_provider("openai/gpt-4o") == "openai"
        assert extract_provider("anthropic/claude-sonnet-4-6") == "anthropic"
        assert extract_provider("gemini/gemini-pro") == "gemini"
        assert extract_provider("xai/grok-2") == "xai"

    def test_without_prefix_requires_named_default(self):
        with pytest.raises(ValueError, match="no provider prefix"):
            extract_provider("gpt-4o")

    def test_custom_default(self):
        assert extract_provider("gpt-4o", default="unknown") == "unknown"
        assert extract_provider("gpt-4o", default=None) is None

    def test_multiple_slashes(self):
        assert extract_provider("bedrock/anthropic.claude-v2") == "bedrock"
        assert extract_provider("azure/deployment/model-name") == "azure"

    def test_empty_string(self):
        with pytest.raises(ValueError, match="no provider prefix"):
            extract_provider("")

    def test_slash_only(self):
        # "/"  -> split("/", 1)[0] == ""
        assert extract_provider("/model-name") == ""


class TestResolveLiteLLMCredentials:
    """Test provider-specific LiteLLM credential parameters."""

    @pytest.fixture
    def tenant_llm_service(self, monkeypatch):
        from config import settings as config
        from framework.services.tenant_llm_service import TenantLLMService

        monkeypatch.setattr(config.settings, "PLATFORM_LLM_API_KEY_SOURCE", "secrets_manager_then_environment")
        svc = TenantLLMService()
        svc.secrets_manager = MagicMock()
        return svc

    async def test_platform_openai_without_managed_secret_defers_to_litellm_environment(
        self, tenant_llm_service, monkeypatch
    ):
        monkeypatch.delenv("OPENAI_API_KEY", raising=False)
        tenant_llm_service._tenant_uses_custom_keys = AsyncMock(return_value=False)
        tenant_llm_service.secrets_manager.get_api_key = AsyncMock(return_value=None)

        resolved = await tenant_llm_service.resolve_litellm_credentials("tenant-a", "openai/gpt-5.4-mini")

        assert resolved.params == {}

    async def test_platform_openai_managed_secret_is_explicit_litellm_key(self, tenant_llm_service):
        tenant_llm_service._tenant_uses_custom_keys = AsyncMock(return_value=False)
        tenant_llm_service.secrets_manager.get_api_key = AsyncMock(return_value="sk-managed-platform")

        resolved = await tenant_llm_service.resolve_litellm_credentials("tenant-a", "openai/gpt-5.4-mini")

        assert resolved.params == {"api_key": "sk-managed-platform"}

    async def test_platform_mode_ignores_active_byo_setting(self, tenant_llm_service):
        tenant_llm_service._tenant_uses_custom_keys = AsyncMock(return_value=True)
        tenant_llm_service._fetch_active_provider_config = AsyncMock()
        tenant_llm_service.secrets_manager.get_api_key = AsyncMock(return_value="sk-managed-platform")

        resolved = await tenant_llm_service.resolve_litellm_credentials(
            "tenant-a",
            "openai/gpt-5.4-mini",
            credential_mode="platform",
        )

        assert resolved.params == {"api_key": "sk-managed-platform"}
        assert resolved.billing_scope_kind == "platform"
        tenant_llm_service._tenant_uses_custom_keys.assert_not_awaited()
        tenant_llm_service._fetch_active_provider_config.assert_not_awaited()

    async def test_byo_mode_ignores_active_platform_setting(self, tenant_llm_service):
        tenant_llm_service._tenant_uses_custom_keys = AsyncMock(return_value=False)
        tenant_llm_service._fetch_active_provider_config = AsyncMock(
            return_value=SimpleNamespace(
                uuid="7697b263-59c6-498e-9130-b5ad9897202c",
                encrypted_api_key="encrypted",
                pricing_authorization="standard_list",
            )
        )
        tenant_llm_service._get_encryption = MagicMock()
        tenant_llm_service._get_encryption.return_value.decrypt.return_value = "sk-byo"
        tenant_llm_service.secrets_manager.get_api_key = AsyncMock(return_value="sk-managed-platform")

        resolved = await tenant_llm_service.resolve_litellm_credentials(
            "tenant-a",
            "openai/gpt-5.4-mini",
            credential_mode="byo",
        )

        assert resolved.params == {"api_key": "sk-byo"}
        assert resolved.billing_scope_kind == "byo"
        tenant_llm_service._tenant_uses_custom_keys.assert_not_awaited()
        tenant_llm_service.secrets_manager.get_api_key.assert_not_awaited()

    async def test_platform_billing_scope_is_shared_across_tenants_and_version_tracks_rotation(
        self, tenant_llm_service, monkeypatch
    ):

        tenant_llm_service._tenant_uses_custom_keys = AsyncMock(return_value=False)
        tenant_llm_service.secrets_manager.get_api_key = AsyncMock(return_value="sk-platform-old")

        tenant_a = await tenant_llm_service.resolve_litellm_credentials("tenant-a", "openai/gpt-5.4-mini")
        tenant_b = await tenant_llm_service.resolve_litellm_credentials("tenant-b", "openai/gpt-5.4-mini")

        tenant_llm_service.secrets_manager.get_api_key.return_value = "sk-platform-rotated"
        rotated = await tenant_llm_service.resolve_litellm_credentials("tenant-a", "openai/gpt-5.4-mini")

        assert tenant_a.billing_scope_id != tenant_b.billing_scope_id
        assert tenant_a.credential_version_id != tenant_b.credential_version_id
        assert rotated.billing_scope_id == tenant_a.billing_scope_id
        assert rotated.credential_version_id != tenant_a.credential_version_id
        assert "sk-platform" not in tenant_a.credential_version_id
        assert "sk-platform" not in rotated.credential_version_id

    async def test_deployed_resolution_needs_no_installation_identity(self, tenant_llm_service, monkeypatch):
        from config import settings as config_settings

        monkeypatch.setattr(config_settings.settings, "ENVIRONMENT", "production")
        tenant_llm_service._tenant_uses_custom_keys = AsyncMock(return_value=False)
        tenant_llm_service.secrets_manager.get_api_key = AsyncMock(return_value="sk-platform")
        credentials = await tenant_llm_service.resolve_litellm_credentials("tenant-a", "openai/gpt-5.4-mini")
        assert credentials.billing_scope_id.startswith("pbs_")
        assert credentials.credential_version_id.startswith("pcv_")

    async def test_byo_scope_survives_key_rotation_while_credential_version_changes(self, tenant_llm_service):
        tenant_llm_service._tenant_uses_custom_keys = AsyncMock(return_value=True)
        tenant_llm_service._fetch_active_provider_config = AsyncMock(
            side_effect=[
                SimpleNamespace(
                    uuid="7697b263-59c6-498e-9130-b5ad9897202c",
                    encrypted_api_key="encrypted-old",
                    pricing_authorization="standard_list",
                ),
                SimpleNamespace(
                    uuid="7697b263-59c6-498e-9130-b5ad9897202c",
                    encrypted_api_key="encrypted-rotated",
                    pricing_authorization="standard_list",
                ),
            ]
        )
        tenant_llm_service._get_encryption = MagicMock()
        tenant_llm_service._get_encryption.return_value.decrypt.side_effect = ["sk-byo-old", "sk-byo-rotated"]

        original = await tenant_llm_service.resolve_litellm_credentials("tenant-a", "anthropic/claude-sonnet-4-5")
        rotated = await tenant_llm_service.resolve_litellm_credentials("tenant-a", "anthropic/claude-sonnet-4-5")

        assert original.params == {"api_key": "sk-byo-old"}
        assert rotated.params == {"api_key": "sk-byo-rotated"}
        assert original.billing_scope_id == rotated.billing_scope_id
        assert original.credential_version_id != rotated.credential_version_id
        assert "tenant-a" not in original.billing_scope_id
        assert "sk-byo" not in original.credential_version_id
        assert tenant_llm_service._fetch_active_provider_config.await_count == 2

    async def test_platform_openrouter_uses_canonical_key_and_request_metadata(self, tenant_llm_service, monkeypatch):
        tenant_llm_service._tenant_uses_custom_keys = AsyncMock(return_value=False)
        tenant_llm_service.secrets_manager.get_api_key = AsyncMock(return_value="sk-managed-openrouter")
        monkeypatch.setenv("OPENROUTER_API_BASE", "https://openrouter.example/api/v1")
        monkeypatch.setenv("OR_SITE_URL", "https://agentflow.example")
        monkeypatch.setenv("OR_APP_NAME", "AgentFlow")

        resolved = await tenant_llm_service.resolve_litellm_credentials(
            "tenant-a",
            "openrouter/openai/gpt-oss-safeguard-20b",
        )

        assert resolved.params == {
            "api_key": "sk-managed-openrouter",
            "base_url": "https://openrouter.example/api/v1",
            "extra_headers": {
                "HTTP-Referer": "https://agentflow.example",
                "X-OpenRouter-Title": "AgentFlow",
            },
        }
        assert resolved.pricing_authorization == "standard_list"

    async def test_bedrock_byo_api_key_auth_returns_region_and_api_key(self, tenant_llm_service):
        from framework.services.tenant_llm_service import BEDROCK_AUTH_MODE_API_KEY, BedrockCredentialPayload

        tenant_llm_service._tenant_uses_custom_keys = AsyncMock(return_value=True)
        tenant_llm_service._fetch_active_provider_config = AsyncMock(
            return_value=SimpleNamespace(
                uuid="bedrock-config",
                encrypted_api_key="encrypted",
                pricing_authorization="standard_list",
            )
        )
        tenant_llm_service._decode_tenant_bedrock_credentials = MagicMock(
            return_value=BedrockCredentialPayload(
                auth_mode=BEDROCK_AUTH_MODE_API_KEY,
                aws_region="us-east-1",
                api_key="bedrock-api-key",
            )
        )

        resolved = await tenant_llm_service.resolve_litellm_credentials(
            "tenant-a",
            "bedrock/anthropic.claude-sonnet-5-5",
        )

        assert resolved.params == {"aws_region_name": "us-east-1", "api_key": "bedrock-api-key"}

    async def test_bedrock_byo_aws_credentials_return_aws_fields(self, tenant_llm_service):
        from framework.services.tenant_llm_service import (
            BEDROCK_AUTH_MODE_AWS_CREDENTIALS,
            BedrockCredentialPayload,
        )

        tenant_llm_service._tenant_uses_custom_keys = AsyncMock(return_value=True)
        tenant_llm_service._fetch_active_provider_config = AsyncMock(
            return_value=SimpleNamespace(
                uuid="bedrock-config",
                encrypted_api_key="encrypted",
                pricing_authorization="standard_list",
            )
        )
        tenant_llm_service._decode_tenant_bedrock_credentials = MagicMock(
            return_value=BedrockCredentialPayload(
                auth_mode=BEDROCK_AUTH_MODE_AWS_CREDENTIALS,
                aws_region="us-west-2",
                aws_access_key_id="AKIATEST",
                aws_secret_access_key="secret-test",
                aws_session_token="session-test",
            )
        )

        resolved = await tenant_llm_service.resolve_litellm_credentials(
            "tenant-a",
            "bedrock/anthropic.claude-sonnet-5-5",
        )

        assert resolved.params == {
            "aws_region_name": "us-west-2",
            "aws_access_key_id": "AKIATEST",
            "aws_secret_access_key": "secret-test",
            "aws_session_token": "session-test",
        }

    async def test_bedrock_byo_rotation_preserves_scope_and_changes_credential_version(self, tenant_llm_service):
        from framework.services.tenant_llm_service import (
            BEDROCK_AUTH_MODE_AWS_CREDENTIALS,
            BedrockCredentialPayload,
        )

        tenant_llm_service._tenant_uses_custom_keys = AsyncMock(return_value=True)
        tenant_llm_service._fetch_active_provider_config = AsyncMock(
            side_effect=[
                SimpleNamespace(
                    uuid="e06640ba-18b4-4d1f-a8c3-24f78be34968",
                    encrypted_api_key="encrypted-old",
                    pricing_authorization="standard_list",
                ),
                SimpleNamespace(
                    uuid="e06640ba-18b4-4d1f-a8c3-24f78be34968",
                    encrypted_api_key="encrypted-rotated",
                    pricing_authorization="standard_list",
                ),
            ]
        )
        tenant_llm_service._decode_tenant_bedrock_credentials = MagicMock(
            side_effect=[
                BedrockCredentialPayload(
                    auth_mode=BEDROCK_AUTH_MODE_AWS_CREDENTIALS,
                    aws_region="us-west-2",
                    aws_access_key_id="AKIAOLD",
                    aws_secret_access_key="secret-old",
                    aws_session_token="session-old",
                ),
                BedrockCredentialPayload(
                    auth_mode=BEDROCK_AUTH_MODE_AWS_CREDENTIALS,
                    aws_region="us-east-1",
                    aws_access_key_id="AKIAROTATED",
                    aws_secret_access_key="secret-rotated",
                    aws_session_token="session-rotated",
                ),
            ]
        )

        original = await tenant_llm_service.resolve_litellm_credentials(
            "tenant-a",
            "bedrock/anthropic.claude-sonnet-5-5",
        )
        rotated = await tenant_llm_service.resolve_litellm_credentials(
            "tenant-a",
            "bedrock/anthropic.claude-sonnet-5-5",
        )

        assert original.billing_scope_id == rotated.billing_scope_id
        assert original.credential_version_id != rotated.credential_version_id
        for secret in ("AKIAOLD", "secret-old", "session-old", "us-west-2"):
            assert secret not in original.credential_version_id

    async def test_platform_bedrock_session_rotation_changes_version_not_billing_scope(
        self, tenant_llm_service, monkeypatch
    ):
        tenant_llm_service._tenant_uses_custom_keys = AsyncMock(return_value=False)
        tenant_llm_service.secrets_manager.get_api_key = AsyncMock(return_value=None)
        monkeypatch.setenv("AWS_REGION", "us-west-2")
        monkeypatch.setenv("AWS_ACCESS_KEY_ID", "AKIATEST")
        monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "secret-test")
        monkeypatch.setenv("AWS_SESSION_TOKEN", "session-one")
        payer_components = MagicMock(
            side_effect=[
                {
                    "auth_mode": "aws_default_chain",
                    "aws_region": "us-west-2",
                    "aws_account_id": "111111111111",
                    "aws_principal_arn": "arn:aws:sts::111111111111:assumed-role/agentflow/session-one",
                    "aws_principal_user_id": "role-id:session-one",
                    "aws_access_key_id": "AKIATEST",
                    "aws_secret_access_key": "secret-test",
                    "aws_session_token": "session-one",
                },
                {
                    "auth_mode": "aws_default_chain",
                    "aws_region": "us-west-2",
                    "aws_account_id": "111111111111",
                    "aws_principal_arn": "arn:aws:sts::111111111111:assumed-role/agentflow/session-two",
                    "aws_principal_user_id": "role-id:session-two",
                    "aws_access_key_id": "AKIATEST",
                    "aws_secret_access_key": "secret-test",
                    "aws_session_token": "session-two",
                },
            ]
        )
        monkeypatch.setattr(
            "framework.services.tenant_llm_service._platform_bedrock_default_chain_components",
            payer_components,
        )

        first = await tenant_llm_service.resolve_litellm_credentials("tenant-a", "bedrock/amazon.nova-lite-v1:0")
        monkeypatch.setenv("AWS_SESSION_TOKEN", "session-two")
        rotated = await tenant_llm_service.resolve_litellm_credentials("tenant-a", "bedrock/amazon.nova-lite-v1:0")

        assert first.billing_scope_id == rotated.billing_scope_id
        assert first.credential_version_id != rotated.credential_version_id
        assert payer_components.call_count == 2

    async def test_platform_bedrock_default_chain_observes_payer_identity(self, tenant_llm_service, monkeypatch):
        tenant_llm_service._tenant_uses_custom_keys = AsyncMock(return_value=False)
        tenant_llm_service.secrets_manager.get_api_key = AsyncMock(return_value=None)
        for env_name in (
            "AWS_ACCESS_KEY_ID",
            "AWS_SECRET_ACCESS_KEY",
            "AWS_SESSION_TOKEN",
            "AWS_PROFILE",
            "AWS_ROLE_ARN",
            "AWS_WEB_IDENTITY_TOKEN_FILE",
        ):
            monkeypatch.delenv(env_name, raising=False)
        monkeypatch.setenv("AWS_REGION", "us-west-2")
        payer_components = MagicMock(
            side_effect=[
                {
                    "auth_mode": "aws_default_chain",
                    "aws_region": "us-west-2",
                    "aws_account_id": "111111111111",
                    "aws_principal_arn": "arn:aws:sts::111111111111:assumed-role/agentflow/session-a",
                    "aws_principal_user_id": "role-id:session-a",
                    "aws_access_key_id": "ASIAONE",
                    "aws_secret_access_key": "secret-one",
                    "aws_session_token": "token-one",
                },
                {
                    "auth_mode": "aws_default_chain",
                    "aws_region": "us-west-2",
                    "aws_account_id": "222222222222",
                    "aws_principal_arn": "arn:aws:sts::222222222222:assumed-role/agentflow/session-b",
                    "aws_principal_user_id": "role-id:session-b",
                    "aws_access_key_id": "ASIATWO",
                    "aws_secret_access_key": "secret-two",
                    "aws_session_token": "token-two",
                },
            ]
        )
        monkeypatch.setattr(
            "framework.services.tenant_llm_service._platform_bedrock_default_chain_components",
            payer_components,
        )

        first = await tenant_llm_service.resolve_litellm_credentials("tenant-a", "bedrock/amazon.nova-lite-v1:0")
        second = await tenant_llm_service.resolve_litellm_credentials("tenant-b", "bedrock/amazon.nova-lite-v1:0")

        assert first.billing_scope_id != second.billing_scope_id
        assert first.credential_version_id != second.credential_version_id
        assert payer_components.call_args_list == [call("us-west-2"), call("us-west-2")]
        for payer_fact in ("111111111111", "222222222222", "ASIAONE", "secret-two", "token-two"):
            assert payer_fact not in f"{first.credential_version_id}:{second.credential_version_id}"

    def test_platform_bedrock_default_chain_components_come_from_frozen_credentials_and_sts(self, monkeypatch):
        from framework.llm.providers import bedrock_identity
        from framework.services.tenant_llm_service import _platform_bedrock_default_chain_components

        monkeypatch.setattr(bedrock_identity, "_sessions", OrderedDict())
        monkeypatch.setattr(bedrock_identity, "_identities", OrderedDict())
        calls: list[tuple[str, str | None]] = []

        class Credentials:
            def get_frozen_credentials(self):
                return SimpleNamespace(access_key="ASIAOBSERVED", secret_key="secret-observed", token="token-observed")

        class StsClient:
            def close(self):
                pass

            def get_caller_identity(self):
                calls.append(("get_caller_identity", None))
                return {
                    "Account": "123456789012",
                    "Arn": "arn:aws:sts::123456789012:assumed-role/agentflow/session",
                    "UserId": "role-id:session",
                }

        class Session:
            def __init__(self, *, region_name: str):
                calls.append(("session", region_name))

            def get_credentials(self):
                calls.append(("get_credentials", None))
                return Credentials()

            def client(self, service_name: str, *, region_name: str, config, **credentials):
                del config
                assert credentials == {
                    "aws_access_key_id": "ASIAOBSERVED",
                    "aws_secret_access_key": "secret-observed",
                    "aws_session_token": "token-observed",
                }
                calls.append((service_name, region_name))
                return StsClient()

        monkeypatch.setattr("boto3.Session", Session)

        components = _platform_bedrock_default_chain_components("us-west-2")
        assert _platform_bedrock_default_chain_components("us-west-2") == components

        assert components == {
            "auth_mode": "aws_default_chain",
            "aws_region": "us-west-2",
            "aws_account_id": "123456789012",
            "aws_principal_arn": "arn:aws:sts::123456789012:assumed-role/agentflow/session",
            "aws_principal_user_id": "role-id:session",
            "aws_access_key_id": "ASIAOBSERVED",
            "aws_secret_access_key": "secret-observed",
            "aws_session_token": "token-observed",
        }
        assert calls == [
            ("session", "us-west-2"),
            ("get_credentials", None),
            ("sts", "us-west-2"),
            ("get_caller_identity", None),
            ("get_credentials", None),
        ]

    def test_bedrock_foundation_model_discovery_filters_and_prefixes_model_ids(self, tenant_llm_service, monkeypatch):
        from framework.services.tenant_llm_service import BEDROCK_AUTH_MODE_AWS_CREDENTIALS, BedrockCredentialPayload

        captured_client_kwargs = {}

        class FakeBedrockClient:
            close = Mock()

            def list_foundation_models(self):
                return {
                    "modelSummaries": [
                        {
                            "modelId": "anthropic.claude-sonnet-5-5",
                            "modelName": "Claude Sonnet 5.5",
                            "providerName": "Anthropic",
                            "inputModalities": ["TEXT", "IMAGE"],
                            "outputModalities": ["TEXT"],
                            "inferenceTypesSupported": ["ON_DEMAND"],
                            "modelLifecycle": {"status": "ACTIVE"},
                        },
                        {
                            "modelId": "stability.sd3-large-v1:0",
                            "modelName": "Stable Diffusion 3 Large",
                            "providerName": "Stability AI",
                            "inputModalities": ["TEXT"],
                            "outputModalities": ["IMAGE"],
                            "inferenceTypesSupported": ["ON_DEMAND"],
                            "modelLifecycle": {"status": "ACTIVE"},
                        },
                        {
                            "modelId": "amazon.nova-provisioned-v1:0",
                            "modelName": "Provisioned Only",
                            "providerName": "Amazon",
                            "inputModalities": ["TEXT"],
                            "outputModalities": ["TEXT"],
                            "inferenceTypesSupported": ["PROVISIONED"],
                            "modelLifecycle": {"status": "ACTIVE"},
                        },
                        {
                            "modelId": "anthropic.claude-legacy-v1:0",
                            "modelName": "Claude Legacy",
                            "providerName": "Anthropic",
                            "inputModalities": ["TEXT"],
                            "outputModalities": ["TEXT"],
                            "inferenceTypesSupported": ["ON_DEMAND"],
                            "modelLifecycle": {"status": "LEGACY"},
                        },
                        {
                            "modelId": "meta.llama4-text-v1:0",
                            "modelName": "Llama 4 Text",
                            "providerName": "Meta",
                            "inputModalities": ["TEXT"],
                            "outputModalities": ["TEXT"],
                            "inferenceTypesSupported": ["ON_DEMAND"],
                            "modelLifecycle": {"status": "ACTIVE"},
                        },
                    ]
                }

            def get_foundation_model_availability(self, modelId):
                if modelId == "meta.llama4-text-v1:0":
                    return {
                        "authorizationStatus": "NOT_AUTHORIZED",
                        "entitlementAvailability": "AVAILABLE",
                        "regionAvailability": "AVAILABLE",
                        "agreementAvailability": {"status": "AVAILABLE"},
                    }
                return {
                    "authorizationStatus": "AUTHORIZED",
                    "entitlementAvailability": "AVAILABLE",
                    "regionAvailability": "AVAILABLE",
                    "agreementAvailability": {"status": "AVAILABLE"},
                }

        def fake_boto3_client(service_name, **kwargs):
            captured_client_kwargs.update({"service_name": service_name, **kwargs})
            return FakeBedrockClient()

        monkeypatch.setattr("boto3.client", fake_boto3_client)

        models = tenant_llm_service._bedrock_discovery._discover_bedrock_foundation_models_sync(
            BedrockCredentialPayload(
                auth_mode=BEDROCK_AUTH_MODE_AWS_CREDENTIALS,
                aws_region="us-west-2",
                aws_access_key_id="AKIATEST",
                aws_secret_access_key="secret-test",
                aws_session_token="session-test",
            )
        )

        FakeBedrockClient.close.assert_called_once()
        assert captured_client_kwargs == {
            "service_name": "bedrock",
            "region_name": "us-west-2",
            "aws_access_key_id": "AKIATEST",
            "aws_secret_access_key": "secret-test",
            "aws_session_token": "session-test",
        }
        assert [model.id for model in models] == ["bedrock/anthropic.claude-sonnet-5-5"]

    def test_bedrock_foundation_model_discovery_rejects_malformed_modalities(self, tenant_llm_service, monkeypatch):
        from framework.services.tenant_llm_service import BEDROCK_AUTH_MODE_AWS_CREDENTIALS, BedrockCredentialPayload

        class FakeBedrockClient:
            close = Mock()

            def list_foundation_models(self):
                return {
                    "modelSummaries": [
                        {
                            "modelId": "anthropic.claude-sonnet-5-5",
                            "modelName": "Claude Sonnet 5.5",
                            "providerName": "Anthropic",
                            "inputModalities": ["TEXT"],
                            "outputModalities": "TEXT",
                            "inferenceTypesSupported": ["ON_DEMAND"],
                            "modelLifecycle": {"status": "ACTIVE"},
                        }
                    ]
                }

            def get_foundation_model_availability(self, modelId):
                return {
                    "authorizationStatus": "AUTHORIZED",
                    "entitlementAvailability": "AVAILABLE",
                    "regionAvailability": "AVAILABLE",
                    "agreementAvailability": {"status": "AVAILABLE"},
                }

        monkeypatch.setattr(
            "boto3.client",
            lambda *_args, **_kwargs: FakeBedrockClient(),
        )

        with pytest.raises(ValueError, match="outputModalities must be a list"):
            tenant_llm_service._bedrock_discovery._discover_bedrock_foundation_models_sync(
                BedrockCredentialPayload(
                    auth_mode=BEDROCK_AUTH_MODE_AWS_CREDENTIALS,
                    aws_region="us-west-2",
                    aws_access_key_id="AKIATEST",
                    aws_secret_access_key="secret-test",
                )
            )

        FakeBedrockClient.close.assert_called_once()

    def test_bedrock_discovery_includes_exact_active_inference_profiles_with_pagination(
        self,
        tenant_llm_service,
        monkeypatch,
    ):
        from framework.services.tenant_llm_service import BEDROCK_AUTH_MODE_AWS_CREDENTIALS, BedrockCredentialPayload

        calls: list[dict[str, object]] = []

        class FakeBedrockClient:
            close = Mock()

            def list_foundation_models(self):
                return {"modelSummaries": []}

            def list_inference_profiles(self, **kwargs):
                calls.append(kwargs)
                if "nextToken" not in kwargs:
                    return {
                        "inferenceProfileSummaries": [
                            {
                                "inferenceProfileId": "us.anthropic.claude-sonnet-4-6",
                                "status": "ACTIVE",
                            },
                            {
                                "inferenceProfileId": "us.anthropic.retired",
                                "status": "INACTIVE",
                            },
                        ],
                        "nextToken": "page-2",
                    }
                return {
                    "inferenceProfileSummaries": [
                        {
                            "inferenceProfileId": "us.amazon.nova-lite-v1:0",
                            "status": "ACTIVE",
                        }
                    ]
                }

        monkeypatch.setattr(
            "boto3.client",
            lambda *_args, **_kwargs: FakeBedrockClient(),
        )
        monkeypatch.setattr(
            "framework.llm.providers.bedrock_access._is_supported_bedrock_model",
            lambda model_id: (
                model_id
                in {
                    "bedrock/us.anthropic.claude-sonnet-4-6",
                    "bedrock/us.amazon.nova-lite-v1:0",
                }
            ),
        )

        models = tenant_llm_service._bedrock_discovery._discover_bedrock_foundation_models_sync(
            BedrockCredentialPayload(
                auth_mode=BEDROCK_AUTH_MODE_AWS_CREDENTIALS,
                aws_region="us-west-2",
                aws_access_key_id="AKIATEST",
                aws_secret_access_key="secret-test",
            )
        )

        assert [model.id for model in models] == [
            "bedrock/us.amazon.nova-lite-v1:0",
            "bedrock/us.anthropic.claude-sonnet-4-6",
        ]
        assert calls == [{"maxResults": 1000}, {"maxResults": 1000, "nextToken": "page-2"}]

    def test_bedrock_target_verification_uses_exact_apis_without_scanning_inventory(
        self,
        tenant_llm_service,
        monkeypatch,
    ):
        from framework.services.tenant_llm_service import BEDROCK_AUTH_MODE_AWS_CREDENTIALS, BedrockCredentialPayload

        calls: list[tuple[str, str]] = []

        class FakeBedrockClient:
            close = Mock()

            def list_foundation_models(self):
                raise AssertionError("runtime access verification must not scan the provider inventory")

            def list_inference_profiles(self, **kwargs):
                calls.append(("profiles", str(kwargs["maxResults"])))
                return {
                    "inferenceProfileSummaries": [
                        {
                            "inferenceProfileId": "us.anthropic.claude-sonnet-4-6",
                            "status": "ACTIVE",
                        },
                        {
                            "inferenceProfileId": "us.anthropic.unrelated",
                            "status": "ACTIVE",
                        },
                    ]
                }

            def get_foundation_model_availability(self, *, modelId):
                calls.append(("foundation", modelId))
                return {
                    "authorizationStatus": "AUTHORIZED",
                    "entitlementAvailability": "AVAILABLE",
                    "regionAvailability": "AVAILABLE",
                    "agreementAvailability": {"status": "AVAILABLE"},
                }

        monkeypatch.setattr(
            "boto3.client",
            lambda *_args, **_kwargs: FakeBedrockClient(),
        )
        target_ids = [
            "bedrock/us.anthropic.claude-sonnet-4-6",
            "bedrock/us.anthropic.not-visible",
            "bedrock/anthropic.claude-sonnet-5-5",
        ]
        monkeypatch.setattr(
            "framework.llm.providers.bedrock_access._is_supported_bedrock_model",
            lambda model_id: model_id in target_ids,
        )

        models = tenant_llm_service._bedrock_discovery._discover_bedrock_model_targets_sync(
            BedrockCredentialPayload(
                auth_mode=BEDROCK_AUTH_MODE_AWS_CREDENTIALS,
                aws_region="us-west-2",
                aws_access_key_id="AKIATEST",
                aws_secret_access_key="secret-test",
            ),
            target_ids,
        )

        assert {model.id for model in models} == {
            "bedrock/us.anthropic.claude-sonnet-4-6",
            "bedrock/anthropic.claude-sonnet-5-5",
        }
        assert calls == [
            ("profiles", "1000"),
            ("foundation", "anthropic.claude-sonnet-5-5"),
        ]

    def test_bedrock_foundation_target_verification_bounds_remote_concurrency(
        self,
        tenant_llm_service,
        monkeypatch,
    ):
        import threading

        from framework.services.tenant_llm_service import BEDROCK_AUTH_MODE_AWS_CREDENTIALS, BedrockCredentialPayload

        target_ids = [f"bedrock/vendor.model-{index}" for index in range(16)]
        barrier = threading.Barrier(8)
        lock = threading.Lock()
        active = 0
        max_active = 0
        calls = 0

        def verify_foundation(_client, _raw_model_id):
            nonlocal active, calls, max_active
            with lock:
                active += 1
                calls += 1
                max_active = max(max_active, active)
            barrier.wait(timeout=1)
            with lock:
                active -= 1
            return True

        monkeypatch.setattr(
            "boto3.client",
            lambda *_args, **_kwargs: Mock(),
        )
        monkeypatch.setattr(
            "framework.llm.providers.bedrock_access._is_supported_bedrock_model", lambda _model_id: True
        )
        monkeypatch.setattr(
            tenant_llm_service._bedrock_discovery,
            "_bedrock_foundation_model_is_available",
            verify_foundation,
        )

        models = tenant_llm_service._bedrock_discovery._discover_bedrock_model_targets_sync(
            BedrockCredentialPayload(
                auth_mode=BEDROCK_AUTH_MODE_AWS_CREDENTIALS,
                aws_region="us-west-2",
                aws_access_key_id="AKIATEST",
                aws_secret_access_key="secret-test",
            ),
            target_ids,
        )

        assert {model.id for model in models} == set(target_ids)
        assert calls == 16
        assert max_active == 8

    async def test_discover_tenant_bedrock_models_requires_saved_credentials(self, tenant_llm_service):
        tenant_llm_service._get_tenant_bedrock_credentials = AsyncMock(return_value=None)

        with pytest.raises(ValueError, match="Stored Bedrock credentials are required"):
            await tenant_llm_service.discover_tenant_bedrock_models("tenant-a", refresh=True)

    async def test_save_bedrock_credentials_requires_successful_model_discovery(self, tenant_llm_service):
        from framework.services.tenant_llm_service import BEDROCK_AUTH_MODE_AWS_CREDENTIALS

        tenant_llm_service.discover_bedrock_models_from_payload = AsyncMock(
            side_effect=ValueError("Bedrock model discovery failed for AWS credentials.")
        )

        with pytest.raises(ValueError, match="Bedrock model discovery failed"):
            await tenant_llm_service.save_bedrock_credentials(
                "tenant-a",
                auth_mode=BEDROCK_AUTH_MODE_AWS_CREDENTIALS,
                aws_region="us-west-2",
                aws_access_key_id="AKIATEST",
                aws_secret_access_key="secret-test",
                user_id="auth0|user",
                allowed_models=["bedrock/anthropic.claude-sonnet-5-5"],
            )

    async def test_save_bedrock_credentials_rejects_whitespace_structured_fields(self, tenant_llm_service):
        from framework.services.tenant_llm_service import BEDROCK_AUTH_MODE_API_KEY

        tenant_llm_service.discover_bedrock_models_from_payload = AsyncMock(return_value=[])

        with pytest.raises(ValueError, match="auth_mode cannot include"):
            await tenant_llm_service.save_bedrock_credentials(
                "tenant-a",
                auth_mode=f" {BEDROCK_AUTH_MODE_API_KEY}",
                aws_region="us-east-1",
                api_key="bedrock-api-key",
                user_id="auth0|user",
            )

        with pytest.raises(ValueError, match="api_key cannot include"):
            await tenant_llm_service.save_bedrock_credentials(
                "tenant-a",
                auth_mode=BEDROCK_AUTH_MODE_API_KEY,
                aws_region="us-east-1",
                api_key=" bedrock-api-key",
                user_id="auth0|user",
            )

        tenant_llm_service.discover_bedrock_models_from_payload.assert_not_awaited()


# ============================================================================
# C. resolve_tenant_litellm_credentials() module-level helper
# ============================================================================


class TestResolveTenantApiKeyModuleLevel:
    """Test the module-level resolve_tenant_litellm_credentials() function."""

    async def test_litellm_credentials_forwards_explicit_credential_mode(self):
        from framework.services.tenant_llm_service import resolve_tenant_litellm_credentials

        expected = ResolvedLiteLLMCredentials(params={"api_key": "sk-byo"}, billing_scope_kind="byo")
        mock_service = MagicMock()
        mock_service.resolve_litellm_credentials = AsyncMock(return_value=expected)

        with patch("framework.services.tenant_llm_service.get_tenant_llm_service", return_value=mock_service):
            resolved = await resolve_tenant_litellm_credentials(
                "tenant-123",
                "openai/gpt-5.4-mini",
                credential_mode="byo",
            )

        assert resolved is expected
        mock_service.resolve_litellm_credentials.assert_awaited_once_with(
            "tenant-123",
            "openai/gpt-5.4-mini",
            credential_mode="byo",
            provider_snapshot=None,
        )


# ============================================================================
# D. Key caching in TenantLLMService
# ============================================================================


class TestKeyCaching:
    """Verify _get_tenant_key caching behaviour (TTL, invalidation, None caching)."""

    @pytest.fixture
    def tenant_llm_service(self):
        from framework.services.tenant_llm_service import TenantLLMService

        svc = TenantLLMService()
        svc.secrets_manager = MagicMock()
        return svc

    async def test_first_call_hits_db_second_returns_cached(self, tenant_llm_service):
        """First _get_tenant_key call delegates to DB; second call returns cache."""
        tenant_llm_service._fetch_and_decrypt_tenant_key = AsyncMock(return_value="sk-decrypted")

        first = await tenant_llm_service._get_tenant_key("t1", "openai")
        second = await tenant_llm_service._get_tenant_key("t1", "openai")

        assert first == "sk-decrypted"
        assert second == "sk-decrypted"
        # Only one DB call
        assert tenant_llm_service._fetch_and_decrypt_tenant_key.await_count == 1

    async def test_cache_expires_after_ttl(self, tenant_llm_service):
        """After TTL, _get_tenant_key re-fetches from DB."""
        tenant_llm_service._fetch_and_decrypt_tenant_key = AsyncMock(return_value="sk-v1")

        await tenant_llm_service._get_tenant_key("t1", "openai")
        assert tenant_llm_service._fetch_and_decrypt_tenant_key.await_count == 1

        # Expire the cache by backdating the expiry timestamp
        cache_key = ("t1", "openai")
        value, _ = tenant_llm_service._key_cache[cache_key]
        tenant_llm_service._key_cache[cache_key] = (value, time.monotonic() - 1)

        tenant_llm_service._fetch_and_decrypt_tenant_key.return_value = "sk-v2"
        result = await tenant_llm_service._get_tenant_key("t1", "openai")
        assert result == "sk-v2"
        assert tenant_llm_service._fetch_and_decrypt_tenant_key.await_count == 2

    async def test_save_tenant_key_invalidates_cache(self, tenant_llm_service):
        """save_tenant_key pops the cached entry for (tenant_id, provider)."""
        # Pre-populate the cache
        tenant_llm_service._key_cache[("t1", "openai")] = ("sk-old", time.monotonic() + 999)

        # Build an async context manager that yields mock_session
        mock_session = MagicMock()
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = None  # No existing config
        mock_result.first.return_value = ([], [])
        mock_session.execute = AsyncMock(return_value=mock_result)
        mock_session.flush = AsyncMock()
        mock_session.commit = AsyncMock()
        mock_session.refresh = AsyncMock()

        mock_db = MagicMock()
        ctx = MagicMock()
        ctx.__aenter__ = AsyncMock(return_value=mock_session)
        ctx.__aexit__ = AsyncMock(return_value=False)
        mock_db.async_session_factory.return_value = ctx

        tenant_llm_service._get_encryption = MagicMock()
        tenant_llm_service._get_encryption.return_value.encrypt.return_value = "encrypted-value"
        tenant_llm_service._lock_model_policy_state_in_session = AsyncMock(
            return_value=_TenantModelPolicyState(
                mode="platform",
                disabled_providers=frozenset(),
                enabled_models=frozenset(),
                disabled_models=frozenset(),
                enabled_embedding_models=frozenset(),
            )
        )

        with patch("framework.services.tenant_llm_service.get_database", AsyncMock(return_value=mock_db)):
            await tenant_llm_service.save_tenant_key(
                "t1",
                "openai",
                "sk-new",
                "user-1",
            )

        # The decrypted key cache should be invalidated.
        assert ("t1", "openai") not in tenant_llm_service._key_cache

    async def test_key_rotation_without_allowed_models_preserves_existing_unavailable_id(self, tenant_llm_service):
        retained = "openai/model-no-longer-returned-by-provider"
        existing = SimpleNamespace(
            uuid="openai-config",
            provider="openai",
            key_source="tenant",
            encrypted_api_key="encrypted-old-key",
            allowed_models=[retained],
            model_preferences=None,
            key_fingerprint=tenant_llm_service._key_metadata("sk-old")[1],
            pricing_authorization="standard_list",
        )
        result = MagicMock()
        result.scalar_one_or_none.return_value = existing
        session = MagicMock()
        session.execute = AsyncMock(return_value=result)
        session.commit = AsyncMock()
        session.refresh = AsyncMock()
        session.flush = AsyncMock()
        session.begin = MagicMock(side_effect=lambda: _committing_begin(session))
        session.__aenter__ = AsyncMock(return_value=session)
        session.__aexit__ = AsyncMock(return_value=False)
        database = SimpleNamespace(async_session_factory=MagicMock(return_value=session))

        @contextlib.asynccontextmanager
        async def database_for_tenant(_tenant_id: str):
            yield database

        tenant_llm_service._database_for_tenant = database_for_tenant
        tenant_llm_service._get_encryption = MagicMock()
        tenant_llm_service._get_encryption.return_value.encrypt.return_value = "encrypted-value"
        tenant_llm_service._lock_model_policy_state_in_session = AsyncMock(
            return_value=SimpleNamespace(mode="platform")
        )
        tenant_llm_service._validate_active_byo_policy_in_session = AsyncMock()
        tenant_llm_service._validate_model_list = MagicMock(
            side_effect=AssertionError("omitted allowlist must not validate")
        )

        saved = await tenant_llm_service.save_tenant_key("tenant-a", "openai", "sk-new", "user-1", allowed_models=None)

        assert saved.allowed_models == [retained]
        assert saved.pricing_authorization == "standard_list"
        tenant_llm_service._validate_model_list.assert_not_called()

    async def test_bedrock_rotation_without_allowed_models_preserves_existing_unavailable_id(self, tenant_llm_service):
        from framework.llm.providers.bedrock_access import (
            BEDROCK_AUTH_MODE_API_KEY,
            BedrockCredentialPayload,
            BedrockDiscoveredModel,
        )

        retained = "bedrock/model-no-longer-returned-by-provider"
        existing = SimpleNamespace(
            uuid="bedrock-config",
            provider="bedrock",
            key_source="tenant",
            encrypted_api_key="encrypted-old-key",
            allowed_models=[retained],
            model_preferences=None,
            key_fingerprint="legacy-access-key-fingerprint",
            pricing_authorization="standard_list",
        )
        result = MagicMock()
        result.scalar_one_or_none.return_value = existing
        session = MagicMock()
        session.execute = AsyncMock(return_value=result)
        session.commit = AsyncMock()
        session.refresh = AsyncMock()
        session.flush = AsyncMock()
        session.begin = MagicMock(side_effect=lambda: _committing_begin(session))
        session.__aenter__ = AsyncMock(return_value=session)
        session.__aexit__ = AsyncMock(return_value=False)
        database = SimpleNamespace(async_session_factory=MagicMock(return_value=session))

        @contextlib.asynccontextmanager
        async def database_for_tenant(_tenant_id: str):
            yield database

        tenant_llm_service._database_for_tenant = database_for_tenant
        tenant_llm_service._get_encryption = MagicMock()
        tenant_llm_service._get_encryption.return_value.encrypt.return_value = "encrypted-value"
        tenant_llm_service._decode_tenant_bedrock_credentials = MagicMock(
            return_value=BedrockCredentialPayload(
                auth_mode=BEDROCK_AUTH_MODE_API_KEY,
                aws_region="us-east-1",
                api_key="bedrock-key",
            )
        )
        tenant_llm_service.discover_bedrock_models_from_payload = AsyncMock(
            return_value=[BedrockDiscoveredModel(id="bedrock/anthropic.claude-sonnet-5-5")]
        )
        tenant_llm_service._lock_model_policy_state_in_session = AsyncMock(
            return_value=SimpleNamespace(mode="platform")
        )
        tenant_llm_service._validate_active_byo_policy_in_session = AsyncMock()
        tenant_llm_service._validate_model_list = MagicMock(
            side_effect=AssertionError("omitted allowlist must not validate")
        )

        saved = await tenant_llm_service.save_bedrock_credentials(
            "tenant-a",
            auth_mode=BEDROCK_AUTH_MODE_API_KEY,
            aws_region="us-east-1",
            api_key="bedrock-key",
            user_id="user-1",
            allowed_models=None,
        )

        assert saved.allowed_models == [retained]
        assert saved.pricing_authorization == "standard_list"
        tenant_llm_service._validate_model_list.assert_not_called()

    async def test_save_tenant_key_integrity_retry_preserves_models_and_uses_byo_policy_gate(self, tenant_llm_service):
        """Concurrent insert recovery keeps the winner's selections and readiness gate."""
        retained = "openai/model-no-longer-returned-by-provider"
        mock_session = MagicMock()
        select_new_result = MagicMock()
        select_new_result.scalar_one_or_none.return_value = None
        select_existing_result = MagicMock()
        existing_config = SimpleNamespace(
            uuid="openai-config",
            provider="openai",
            encrypted_api_key="encrypted-value",
            key_fingerprint=tenant_llm_service._key_metadata("sk-new")[1],
            pricing_authorization="standard_list",
            allowed_models=[retained],
        )
        select_existing_result.scalar_one.return_value = existing_config
        mock_session.execute = AsyncMock(side_effect=[select_new_result, select_existing_result])
        mock_session.commit = AsyncMock(side_effect=[IntegrityError("INSERT", {}, Exception("duplicate key")), None])
        mock_session.rollback = AsyncMock()
        mock_session.refresh = AsyncMock()
        mock_db = MagicMock()
        ctx = MagicMock()
        ctx.__aenter__ = AsyncMock(return_value=mock_session)
        ctx.__aexit__ = AsyncMock(return_value=False)
        mock_db.async_session_factory.return_value = ctx
        tenant_llm_service._get_encryption = MagicMock()
        tenant_llm_service._get_encryption.return_value.encrypt.return_value = "encrypted-value"
        tenant_llm_service._lock_model_policy_state_in_session = AsyncMock(
            return_value=SimpleNamespace(
                mode="platform",
                disabled_providers=frozenset(),
                enabled_models=frozenset(),
                disabled_models=frozenset(),
                enabled_embedding_models=frozenset(),
            )
        )
        tenant_llm_service._validate_active_byo_policy_in_session = AsyncMock()

        with patch("framework.services.tenant_llm_service.get_database", AsyncMock(return_value=mock_db)):
            saved = await tenant_llm_service.save_tenant_key(
                "t1",
                "openai",
                "sk-new",
                "user-1",
            )

        assert saved.allowed_models == [retained]
        assert tenant_llm_service._validate_active_byo_policy_in_session.await_count == 2
        assert tenant_llm_service._lock_model_policy_state_in_session.await_count == 2

    async def test_delete_tenant_key_invalidates_cache(self, tenant_llm_service):
        """delete_tenant_key pops cached entries for the deleted config's tenant+provider."""
        tenant_llm_service._key_cache[("t1", "openai")] = ("sk-cached", time.monotonic() + 999)

        mock_config = MagicMock()
        mock_config.provider = "openai"

        mock_session = MagicMock()
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = mock_config
        mock_session.execute = AsyncMock(return_value=mock_result)
        mock_session.commit = AsyncMock()

        mock_db = MagicMock()
        ctx = MagicMock()
        ctx.__aenter__ = AsyncMock(return_value=mock_session)
        ctx.__aexit__ = AsyncMock(return_value=False)
        mock_db.async_session_factory.return_value = ctx
        tenant_llm_service._lock_model_policy_state_in_session = AsyncMock(
            return_value=SimpleNamespace(
                mode="platform",
                disabled_providers=frozenset(),
                enabled_models=frozenset(),
                disabled_models=frozenset(),
                enabled_embedding_models=frozenset(),
            )
        )

        with patch("framework.services.tenant_llm_service.get_database", AsyncMock(return_value=mock_db)):
            deleted = await tenant_llm_service.delete_tenant_key("t1", "cfg-uuid", "user-1")

        assert deleted is True
        tenant_llm_service._lock_model_policy_state_in_session.assert_awaited_once_with(mock_session)
        assert ("t1", "openai") not in tenant_llm_service._key_cache

    async def test_none_result_is_cached(self, tenant_llm_service):
        """Unconfigured providers (None) are also cached to avoid repeated DB hits."""
        tenant_llm_service._fetch_and_decrypt_tenant_key = AsyncMock(return_value=None)

        first = await tenant_llm_service._get_tenant_key("t1", "xai")
        second = await tenant_llm_service._get_tenant_key("t1", "xai")

        assert first is None
        assert second is None
        # Only one DB call despite two _get_tenant_key calls
        assert tenant_llm_service._fetch_and_decrypt_tenant_key.await_count == 1


# ============================================================================
# E. Auto-resolve tenant_id from ContextVar in LLM service
# ============================================================================


class _BudgetSentinel(RuntimeError):
    """Sentinel exception to short-circuit after budget check, capturing the resolved tenant_id."""

    def __init__(self, tenant_id):
        self.resolved_tenant_id = tenant_id
        super().__init__("sentinel")


async def _pass_through_resolved_model(_tenant_id, model, **_kwargs):
    return SimpleNamespace(model=model, policy=SimpleNamespace(mode="platform"))


class TestAutoResolveTenantId:
    """
    Verify that create_chat_completion and create_response auto-resolve
    tenant_id from the ContextVar when not explicitly provided.

    Strategy: mock admit_llm_request to raise a sentinel exception that
    captures the tenant_id argument.  This lets us inspect the resolved
    value without needing to mock the entire LLM call chain.
    """

    @pytest.fixture(autouse=True)
    def _clear_ctx(self):
        clear_context()
        yield
        clear_context()

    @pytest.fixture(autouse=True)
    def _patch_resolve_tenant_model(self):
        """`create_chat_completion` and `create_response` both run
        `resolve_tenant_model` before reserving capacity. Patch it to a
        pass-through so these tests don't hit the tenant DB."""
        with (
            patch(
                "framework.llm.litellm_service.resolve_tenant_model",
                new_callable=AsyncMock,
                side_effect=_pass_through_resolved_model,
            ),
            patch(
                "framework.llm.litellm_service._resolve_dispatch_credentials",
                new_callable=AsyncMock,
                return_value=_TEST_CREDENTIALS,
            ),
            patch(
                "framework.billing.provider_charge_plan.capture_provider_charge_plan",
                new_callable=AsyncMock,
                return_value=ProviderChargePlan(
                    installation_id="installation-test",
                    billing_scope_id="billing-scope-test",
                    credential_version_id="credential-version-test",
                    provider="openai",
                    operation="chat_completion",
                    effective_at=datetime(2026, 9, 7, tzinfo=timezone.utc),
                    request_dimensions={},
                ),
            ),
        ):
            yield

    @staticmethod
    def _budget_spy(tenant_id, context=None, response_metadata=None, reservation_amount=None):  # noqa: ARG004
        raise _BudgetSentinel(tenant_id)

    @staticmethod
    def _make_litellm_service():
        from framework.llm.litellm_service import LiteLLMService

        svc = LiteLLMService.__new__(LiteLLMService)
        svc.default_model = "openai/gpt-5.4-mini"
        svc.request_timeout = 60
        return svc

    async def test_auto_resolve_from_context_var_chat(self):
        """create_chat_completion auto-resolves tenant_id from ContextVar."""
        svc = self._make_litellm_service()
        current_tenant_id.set("ctx-tenant-42")

        with (
            patch(
                "framework.llm.litellm_service.admit_llm_request",
                new_callable=AsyncMock,
                side_effect=self._budget_spy,
            ),
            pytest.raises(_BudgetSentinel) as exc_info,
        ):
            await svc.create_chat_completion(
                messages=[{"role": "user", "content": "hello"}],
                model="openai/gpt-5.4-mini",
                temperature=0.7,
                stream=False,
                tenant_id=None,
            )

        assert exc_info.value.resolved_tenant_id == "ctx-tenant-42"

    async def test_auto_resolve_from_context_var_response(self):
        """create_response auto-resolves tenant_id from ContextVar."""
        svc = self._make_litellm_service()
        current_tenant_id.set("ctx-tenant-99")

        with (
            patch(
                "framework.llm.litellm_service.admit_llm_request",
                new_callable=AsyncMock,
                side_effect=self._budget_spy,
            ),
            patch(
                "framework.llm.litellm_service.resolve_tenant_model",
                new_callable=AsyncMock,
                side_effect=_pass_through_resolved_model,
            ),
            pytest.raises(_BudgetSentinel) as exc_info,
        ):
            await svc.create_response(
                messages=[{"role": "user", "content": "hello"}],
                model="openai/gpt-5.4-mini",
                temperature=0.7,
                stream=False,
                tenant_id=None,
            )

        assert exc_info.value.resolved_tenant_id == "ctx-tenant-99"

    async def test_explicit_tenant_id_used_as_is(self):
        """When tenant_id is explicitly provided, ContextVar is NOT consulted."""
        svc = self._make_litellm_service()
        current_tenant_id.set("ctx-should-be-ignored")

        with (
            patch(
                "framework.llm.litellm_service.admit_llm_request",
                new_callable=AsyncMock,
                side_effect=self._budget_spy,
            ),
            pytest.raises(_BudgetSentinel) as exc_info,
        ):
            await svc.create_chat_completion(
                messages=[{"role": "user", "content": "hello"}],
                model="openai/gpt-5.4-mini",
                temperature=0.7,
                stream=False,
                tenant_id="explicit-tenant",
            )

        assert exc_info.value.resolved_tenant_id == "explicit-tenant"

    async def test_missing_tenant_is_rejected_before_budget_or_provider_access(self):
        from framework.llm.litellm_service import LLMUsageAccountingError

        svc = self._make_litellm_service()
        with patch("framework.llm.litellm_service.admit_llm_request", new_callable=AsyncMock) as budget:
            with pytest.raises(LLMUsageAccountingError, match="requires a tenant_id"):
                await svc.create_chat_completion(
                    messages=[{"role": "user", "content": "hello"}],
                    model="openai/gpt-5.4-mini",
                    temperature=0.7,
                    stream=False,
                    tenant_id=None,
                )
            budget.assert_not_awaited()


# ============================================================================
# F. Error propagation in embedder and reranker
# ============================================================================


class TestEmbedderErrorPropagation:
    """Credential-resolution errors must propagate through the embedder."""

    @pytest.fixture(autouse=True)
    def _clear_ctx(self):
        clear_context()
        yield
        clear_context()

    @pytest.fixture(autouse=True)
    def _patch_provider_dispatch_attempt(self):
        with patch(
            "framework.knowledge.embedders.litellm_embedder.arm_provider_dispatch_accounting",
            new=AsyncMock(return_value=None),
        ):
            yield

    async def test_runtime_error_propagates_through_embed_documents(self):
        from framework.knowledge.embedders.litellm_embedder import LiteLLMEmbedder

        embedder = LiteLLMEmbedder(model="openai/text-embedding-3-small")
        current_tenant_id.set("byok-tenant")

        with (
            patch(
                "framework.knowledge.embedders.litellm_embedder.admit_llm_request",
                new_callable=AsyncMock,
            ),
            patch(
                "framework.knowledge.embedders.litellm_embedder.resolve_tenant_litellm_credentials",
                new_callable=AsyncMock,
                side_effect=RuntimeError("No key for provider 'openai'"),
            ),
            patch(
                "framework.knowledge.embedders.litellm_embedder.validate_tenant_embedding_model",
                new_callable=AsyncMock,
                return_value=None,
            ),
            pytest.raises(RuntimeError, match="No key for provider"),
        ):
            await embedder.embed_documents(["some text"])

    async def test_runtime_error_propagates_through_embed_query(self):
        from framework.knowledge.embedders.litellm_embedder import LiteLLMEmbedder

        embedder = LiteLLMEmbedder(model="openai/text-embedding-3-small")
        current_tenant_id.set("byok-tenant")

        with (
            patch(
                "framework.knowledge.embedders.litellm_embedder.admit_llm_request",
                new_callable=AsyncMock,
            ),
            patch(
                "framework.knowledge.embedders.litellm_embedder.resolve_tenant_litellm_credentials",
                new_callable=AsyncMock,
                side_effect=RuntimeError("No key for provider 'openai'"),
            ),
            patch(
                "framework.knowledge.embedders.litellm_embedder.validate_tenant_embedding_model",
                new_callable=AsyncMock,
                return_value=None,
            ),
            pytest.raises(RuntimeError, match="No key for provider"),
        ):
            await embedder.embed_query("some query")

    async def test_non_runtime_error_wrapped_in_embed_documents(self):
        """Non-RuntimeError exceptions are caught and wrapped in RuntimeError."""
        from framework.knowledge.embedders.litellm_embedder import LiteLLMEmbedder

        embedder = LiteLLMEmbedder(model="openai/text-embedding-3-small")
        current_tenant_id.set("some-tenant")

        with (
            patch(
                "framework.knowledge.embedders.litellm_embedder.admit_llm_request",
                new_callable=AsyncMock,
            ),
            patch(
                "framework.knowledge.embedders.litellm_embedder.resolve_tenant_litellm_credentials",
                new_callable=AsyncMock,
                return_value=_TEST_CREDENTIALS,
            ),
            patch(
                "framework.knowledge.embedders.litellm_embedder.validate_tenant_embedding_model",
                new_callable=AsyncMock,
                return_value=None,
            ),
            patch("litellm.aembedding", new_callable=AsyncMock, side_effect=ConnectionError("network error")),
            pytest.raises(RuntimeError, match="Failed to generate embeddings"),
        ):
            await embedder.embed_documents(["some text"])

    async def test_non_runtime_error_wrapped_in_embed_query(self):
        """Non-RuntimeError in embed_query is caught and wrapped."""
        from framework.knowledge.embedders.litellm_embedder import LiteLLMEmbedder

        embedder = LiteLLMEmbedder(model="openai/text-embedding-3-small")
        current_tenant_id.set("some-tenant")

        with (
            patch(
                "framework.knowledge.embedders.litellm_embedder.admit_llm_request",
                new_callable=AsyncMock,
            ),
            patch(
                "framework.knowledge.embedders.litellm_embedder.resolve_tenant_litellm_credentials",
                new_callable=AsyncMock,
                return_value=_TEST_CREDENTIALS,
            ),
            patch(
                "framework.knowledge.embedders.litellm_embedder.validate_tenant_embedding_model",
                new_callable=AsyncMock,
                return_value=None,
            ),
            patch("litellm.aembedding", new_callable=AsyncMock, side_effect=ConnectionError("network error")),
            pytest.raises(RuntimeError, match="Failed to embed query"),
        ):
            await embedder.embed_query("some query")


class TestRerankerErrorPropagation:
    """RuntimeError from tenant credential resolution must propagate through the reranker."""

    @pytest.fixture(autouse=True)
    def _clear_ctx(self):
        clear_context()
        yield
        clear_context()

    @pytest.fixture(autouse=True)
    def _patch_provider_dispatch_attempt(self):
        with patch(
            "framework.knowledge.rerankers.litellm_reranker.arm_provider_dispatch_accounting",
            new=AsyncMock(return_value=None),
        ):
            yield

    def _make_documents(self, n: int = 3):
        from framework.knowledge.document import Document

        return [Document(content=f"Document {i} content") for i in range(n)]

    async def test_runtime_error_propagates_through_rerank(self):
        from framework.knowledge.rerankers.litellm_reranker import LiteLLMReranker

        reranker = LiteLLMReranker(model="cohere/rerank-english-v3.0")
        docs = self._make_documents()
        current_tenant_id.set("byok-tenant")

        with (
            patch(
                "framework.knowledge.rerankers.litellm_reranker.admit_llm_request",
                new=AsyncMock(return_value=None),
            ),
            patch(
                "framework.knowledge.rerankers.litellm_reranker.resolve_tenant_litellm_credentials",
                new_callable=AsyncMock,
                side_effect=RuntimeError("No key for provider 'cohere'"),
            ),
            patch(
                "framework.knowledge.rerankers.litellm_reranker.resolve_tenant_model",
                new_callable=AsyncMock,
                side_effect=_pass_through_resolved_model,
            ),
            pytest.raises(RuntimeError, match="No key for provider"),
        ):
            await reranker.rerank("query", docs)

    @pytest.mark.usefixtures("reviewed_rerank_test_price")
    async def test_arerank_failure_raises(self):
        """Reranker API failures propagate so misconfigured rerank models surface."""
        from framework.knowledge.rerankers import litellm_reranker as reranker_module
        from framework.knowledge.rerankers.litellm_reranker import LiteLLMReranker

        reranker = LiteLLMReranker(model="cohere/rerank-english-v3.0", top_n=2)
        docs = self._make_documents(5)
        current_tenant_id.set("some-tenant")
        log_warning = MagicMock()

        with (
            patch(
                "framework.knowledge.rerankers.litellm_reranker.admit_llm_request",
                new=AsyncMock(return_value=None),
            ),
            patch(
                "framework.knowledge.rerankers.litellm_reranker.resolve_tenant_litellm_credentials",
                new_callable=AsyncMock,
                return_value=_TEST_CREDENTIALS,
            ),
            patch(
                "framework.knowledge.rerankers.litellm_reranker.resolve_tenant_model",
                new_callable=AsyncMock,
                side_effect=_pass_through_resolved_model,
            ),
            patch("litellm.arerank", new_callable=AsyncMock, side_effect=ConnectionError("network error")),
            patch.object(reranker_module.logger, "warning", log_warning),
            pytest.raises(ConnectionError),
        ):
            await reranker.rerank("query", docs)

        assert any(call.kwargs.get("event") == "rerank.provider_call_failed" for call in log_warning.call_args_list)


# ============================================================================
# G. Budget gating in embedder and reranker
# ============================================================================


class TestBudgetGating:
    """admit_llm_request is called and admission errors propagate."""

    @pytest.fixture(autouse=True)
    def _clear_ctx(self):
        clear_context()
        yield
        clear_context()

    @pytest.fixture(autouse=True)
    def _patch_provider_dispatch_attempt(self):
        with (
            patch(
                "framework.knowledge.embedders.litellm_embedder.arm_provider_dispatch_accounting",
                new=AsyncMock(return_value=None),
            ),
            patch(
                "framework.knowledge.rerankers.litellm_reranker.arm_provider_dispatch_accounting",
                new=AsyncMock(return_value=None),
            ),
        ):
            yield

    @pytest.fixture(autouse=True)
    def _patch_resolve_tenant_model(self):
        """Default tenant-model resolution to identity so the embedder /
        reranker don't hit the tenant DB during these unit tests.

        Both the embedder and the reranker import ``resolve_tenant_model``
        at module level, so the local reference is captured at import time
        and source-module patches are invisible to them. Patch each
        consumer site so individual tests don't have to."""

        async def _identity(_tenant_id, model, **_kwargs):
            return SimpleNamespace(model=model, policy=SimpleNamespace(mode="platform"))

        with (
            patch(
                "framework.knowledge.rerankers.litellm_reranker.resolve_tenant_model",
                new_callable=AsyncMock,
                side_effect=_identity,
            ),
            patch(
                "framework.knowledge.embedders.litellm_embedder.validate_tenant_embedding_model",
                new_callable=AsyncMock,
                return_value=None,
            ),
        ):
            yield

    async def test_embed_documents_calls_budget_check(self):
        from framework.knowledge.embedders.litellm_embedder import LiteLLMEmbedder

        embedder = LiteLLMEmbedder(model="openai/text-embedding-3-small")
        current_tenant_id.set("budget-tenant")

        mock_embedding_response = MagicMock()
        mock_embedding_response.data = [{"embedding": [0.1, 0.2, 0.3]}]

        with (
            patch(
                "framework.knowledge.embedders.litellm_embedder.admit_llm_request",
                new=AsyncMock(return_value=None),
            ) as mock_budget,
            patch(
                "framework.knowledge.embedders.litellm_embedder.resolve_tenant_litellm_credentials",
                new_callable=AsyncMock,
                return_value=_TEST_CREDENTIALS,
            ),
            patch(
                "framework.knowledge.embedders.litellm_embedder.validate_tenant_embedding_model",
                new_callable=AsyncMock,
                return_value=None,
            ),
            patch(
                "framework.knowledge.embedders.litellm_embedder.record_raw_embedding_usage",
                new_callable=AsyncMock,
            ),
            patch(
                "framework.knowledge.embedders.litellm_embedder.aembedding_with_exact_provider_receipt",
                new_callable=AsyncMock,
                return_value=mock_embedding_response,
            ),
        ):
            await embedder.embed_documents(["test doc"])
            mock_budget.assert_awaited_once_with("budget-tenant")

    async def test_embed_query_calls_budget_check(self):
        from framework.knowledge.embedders.litellm_embedder import LiteLLMEmbedder

        embedder = LiteLLMEmbedder(model="openai/text-embedding-3-small")
        current_tenant_id.set("budget-tenant")

        mock_embedding_response = MagicMock()
        mock_embedding_response.data = [{"embedding": [0.1, 0.2, 0.3]}]

        with (
            patch(
                "framework.knowledge.embedders.litellm_embedder.admit_llm_request",
                new=AsyncMock(return_value=None),
            ) as mock_budget,
            patch(
                "framework.knowledge.embedders.litellm_embedder.resolve_tenant_litellm_credentials",
                new_callable=AsyncMock,
                return_value=_TEST_CREDENTIALS,
            ),
            patch(
                "framework.knowledge.embedders.litellm_embedder.validate_tenant_embedding_model",
                new_callable=AsyncMock,
                return_value=None,
            ),
            patch(
                "framework.knowledge.embedders.litellm_embedder.record_raw_embedding_usage",
                new_callable=AsyncMock,
            ),
            patch(
                "framework.knowledge.embedders.litellm_embedder.aembedding_with_exact_provider_receipt",
                new_callable=AsyncMock,
                return_value=mock_embedding_response,
            ),
        ):
            await embedder.embed_query("test query")
            mock_budget.assert_awaited_once_with("budget-tenant")

    async def test_rerank_calls_budget_check(self):
        from litellm.types.rerank import RerankResponse

        from framework.knowledge.document import Document
        from framework.knowledge.rerankers.litellm_reranker import LiteLLMReranker

        reranker = LiteLLMReranker(model="cohere/rerank-v4.0-fast")
        docs = [Document(content="doc 1"), Document(content="doc 2")]
        current_tenant_id.set("budget-tenant")

        mock_rerank_response = RerankResponse(
            id="rerank-budget-test",
            results=[{"index": 0, "relevance_score": 0.9}, {"index": 1, "relevance_score": 0.7}],
            meta={"billed_units": {"search_units": 1}},
        )

        with (
            patch(
                "framework.knowledge.rerankers.litellm_reranker.admit_llm_request",
                new=AsyncMock(return_value=None),
            ) as mock_budget,
            patch(
                "framework.knowledge.rerankers.litellm_reranker.resolve_tenant_litellm_credentials",
                new_callable=AsyncMock,
                return_value=_TEST_CREDENTIALS,
            ),
            patch(
                "framework.knowledge.rerankers.litellm_reranker.resolve_tenant_model",
                new_callable=AsyncMock,
                side_effect=_pass_through_resolved_model,
            ),
            patch(
                "framework.knowledge.rerankers.litellm_reranker.record_llm_usage_event",
                new=AsyncMock(return_value=True),
            ),
            patch("litellm.arerank", new_callable=AsyncMock, return_value=mock_rerank_response),
        ):
            await reranker.rerank("query", docs)
            mock_budget.assert_awaited_once_with("budget-tenant")

    async def test_budget_exceeded_propagates_through_embed_documents(self):
        from framework.knowledge.embedders.litellm_embedder import LiteLLMEmbedder

        embedder = LiteLLMEmbedder(model="openai/text-embedding-3-small")
        current_tenant_id.set("over-budget-tenant")

        with (
            patch(
                "framework.knowledge.embedders.litellm_embedder.admit_llm_request",
                new_callable=AsyncMock,
                side_effect=RuntimeError("budget exceeded"),
            ),
            pytest.raises(RuntimeError, match="budget exceeded"),
        ):
            await embedder.embed_documents(["test"])

    async def test_budget_exceeded_propagates_through_embed_query(self):
        from framework.knowledge.embedders.litellm_embedder import LiteLLMEmbedder

        embedder = LiteLLMEmbedder(model="openai/text-embedding-3-small")
        current_tenant_id.set("over-budget-tenant")

        with (
            patch(
                "framework.knowledge.embedders.litellm_embedder.resolve_tenant_litellm_credentials",
                new=AsyncMock(return_value=_TEST_CREDENTIALS),
            ),
            patch(
                "framework.knowledge.embedders.litellm_embedder.admit_llm_request",
                new_callable=AsyncMock,
                side_effect=RuntimeError("budget exceeded"),
            ),
            pytest.raises(RuntimeError, match="budget exceeded"),
        ):
            await embedder.embed_query("test")

    async def test_budget_exceeded_propagates_through_rerank(self):
        from framework.knowledge.document import Document
        from framework.knowledge.rerankers.litellm_reranker import LiteLLMReranker

        reranker = LiteLLMReranker(model="cohere/rerank-english-v3.0")
        docs = [Document(content="doc")]
        current_tenant_id.set("over-budget-tenant")

        with (
            patch(
                "framework.knowledge.rerankers.litellm_reranker.resolve_tenant_model",
                new_callable=AsyncMock,
                side_effect=_pass_through_resolved_model,
            ),
            patch(
                "framework.knowledge.rerankers.litellm_reranker.admit_llm_request",
                new_callable=AsyncMock,
                side_effect=RuntimeError("budget exceeded"),
            ),
            pytest.raises(RuntimeError, match="budget exceeded"),
        ):
            await reranker.rerank("query", docs)


# ============================================================================
# H. TenantLLMService singleton
# ============================================================================


class TestSingleton:
    """Verify get_tenant_llm_service returns the same instance."""

    def test_singleton_returns_same_instance(self):
        import framework.services.tenant_llm_service as mod

        # Reset the cached singleton so the test is hermetic.
        mod.get_tenant_llm_service.cache_clear()
        try:
            first = mod.get_tenant_llm_service()
            second = mod.get_tenant_llm_service()
            assert first is second
        finally:
            mod.get_tenant_llm_service.cache_clear()


@pytest.fixture
def reviewed_rerank_test_price(monkeypatch):
    from decimal import Decimal

    from framework.billing import code_pricing
    from framework.llm import operation_catalog
    from framework.llm.operation_catalog import OperationPrice

    prices = {
        **operation_catalog.OPERATION_PRICES,
        "cohere/rerank-english-v3.0": OperationPrice(
            "rerank", "input_tokens", "token", Decimal(1), Decimal("0.000001"), "test-fixture"
        ),
    }
    monkeypatch.setattr(operation_catalog, "OPERATION_PRICES", prices)
    monkeypatch.setattr(code_pricing, "OPERATION_PRICES", prices)
