"""
Unit tests for BYOK (Bring Your Own Key) tenant_id plumbing.

Covers the full chain: extract_provider utility, TenantLLMService.resolve_api_key,
module-level resolve_tenant_api_key, key caching with TTL and invalidation,
auto-resolve tenant_id from ContextVar in LLM service methods, RuntimeError
propagation through embedder/reranker, and budget gating.

No database required -- all external dependencies are mocked.
"""

import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy.exc import IntegrityError

from framework.context.tool_context import clear_context, current_tenant_id
from framework.llm.utils import extract_provider

pytestmark = [pytest.mark.unit, pytest.mark.fast]


# ============================================================================
# A. extract_provider()
# ============================================================================


class TestExtractProvider:
    """Verify extract_provider parses litellm model strings correctly."""

    def test_with_provider_prefix(self):
        assert extract_provider("openai/gpt-4o") == "openai"
        assert extract_provider("anthropic/claude-sonnet-4-20250514") == "anthropic"
        assert extract_provider("gemini/gemini-pro") == "gemini"
        assert extract_provider("xai/grok-2") == "xai"

    def test_without_prefix_returns_default(self):
        assert extract_provider("gpt-4o") == "openai"

    def test_custom_default(self):
        assert extract_provider("gpt-4o", default="unknown") == "unknown"
        assert extract_provider("gpt-4o", default=None) is None

    def test_multiple_slashes(self):
        assert extract_provider("bedrock/anthropic.claude-v2") == "bedrock"
        assert extract_provider("azure/deployment/model-name") == "azure"

    def test_empty_string(self):
        assert extract_provider("") == "openai"

    def test_slash_only(self):
        # "/"  -> split("/", 1)[0] == ""
        assert extract_provider("/model-name") == ""


# ============================================================================
# B. TenantLLMService.resolve_api_key()
# ============================================================================


class TestResolveApiKey:
    """Test resolve_api_key on TenantLLMService."""

    @pytest.fixture
    def service(self):
        from framework.services.tenant_llm_service import TenantLLMService

        svc = TenantLLMService()
        svc.secrets_manager = MagicMock()
        return svc

    async def test_none_tenant_returns_none(self, service):
        result = await service.resolve_api_key(None, "openai/gpt-4o")
        assert result is None

    async def test_empty_tenant_returns_none(self, service):
        result = await service.resolve_api_key("", "openai/gpt-4o")
        assert result is None

    async def test_non_byok_tenant_returns_syncly_key(self, service):
        """Non-BYOK tenant (uses Syncly keys) -> returns the Syncly default key."""
        service._tenant_uses_custom_keys = AsyncMock(return_value=False)
        service.secrets_manager.get_api_key = AsyncMock(return_value="sk-syncly-key")

        result = await service.resolve_api_key("tenant-abc", "openai/gpt-4o")
        assert result == "sk-syncly-key"

    async def test_non_byok_tenant_no_syncly_key_returns_none(self, service):
        """Non-BYOK tenant but no Syncly key available -> returns None."""
        service._tenant_uses_custom_keys = AsyncMock(return_value=False)
        service.secrets_manager.get_api_key = AsyncMock(return_value=None)

        result = await service.resolve_api_key("tenant-abc", "openai/gpt-4o")
        assert result is None

    async def test_non_byok_google_uses_gemini_env_key_when_syncly_key_missing(self, service):
        """Google platform calls use GEMINI_API_KEY when no platform secret is configured."""
        service._tenant_uses_custom_keys = AsyncMock(return_value=False)
        service.secrets_manager.get_api_key = AsyncMock(return_value=None)

        with patch.dict("os.environ", {"GEMINI_API_KEY": "AIza-local-gemini"}):
            result = await service.resolve_api_key("tenant-abc", "gemini/gemini-2.5-flash")

        assert result == "AIza-local-gemini"

    async def test_non_byok_openrouter_uses_env_key_when_syncly_key_missing(self, service, monkeypatch):
        """OpenRouter platform calls use OPENROUTER_API_KEY when no platform secret is configured."""
        service._tenant_uses_custom_keys = AsyncMock(return_value=False)
        service.secrets_manager.get_api_key = AsyncMock(return_value=None)

        with patch.dict("os.environ", {"OPENROUTER_API_KEY": "sk-or-local"}):
            result = await service.resolve_api_key("tenant-abc", "openrouter/openai/gpt-5.4-nano")

        assert result == "sk-or-local"

    async def test_byok_tenant_with_key_returns_key(self, service):
        """BYOK tenant with configured key -> returns the decrypted key."""
        service._tenant_uses_custom_keys = AsyncMock(return_value=True)
        service._get_tenant_key = AsyncMock(return_value="sk-tenant-decrypted")

        result = await service.resolve_api_key("tenant-byok", "anthropic/claude-sonnet-4-20250514")
        assert result == "sk-tenant-decrypted"
        service._get_tenant_key.assert_awaited_once_with("tenant-byok", "anthropic")

    async def test_byok_tenant_missing_key_raises_runtime_error(self, service):
        """BYOK tenant missing provider key -> raises RuntimeError."""
        service._tenant_uses_custom_keys = AsyncMock(return_value=True)
        service._get_tenant_key = AsyncMock(return_value=None)

        with pytest.raises(RuntimeError, match="no key was found for provider 'openai'"):
            await service.resolve_api_key("tenant-byok", "openai/gpt-4o")

    async def test_unsupported_provider_for_syncly_returns_none(self, service):
        """Unsupported provider (ValueError from SecretsManager) -> returns None."""
        service._tenant_uses_custom_keys = AsyncMock(return_value=False)
        service.secrets_manager.get_api_key = AsyncMock(side_effect=ValueError("Invalid provider"))

        result = await service.resolve_api_key("tenant-abc", "cohere/rerank-english-v3.0")
        assert result is None

    async def test_provider_resolved_from_supported_model_string(self, service):
        """Gemini LiteLLM routes still resolve the tenant key provider as Google."""
        service._tenant_uses_custom_keys = AsyncMock(return_value=True)
        service._get_tenant_key = AsyncMock(return_value="sk-key")

        await service.resolve_api_key("t1", "gemini/gemini-2.5-flash")
        service._get_tenant_key.assert_awaited_with("t1", "google")

    async def test_provider_defaults_to_openai_without_slash(self, service):
        """Model without provider prefix defaults to 'openai'."""
        service._tenant_uses_custom_keys = AsyncMock(return_value=True)
        service._get_tenant_key = AsyncMock(return_value="sk-key")

        await service.resolve_api_key("t1", "gpt-4o")
        service._get_tenant_key.assert_awaited_with("t1", "openai")


class TestResolveLiteLLMCredentials:
    """Test provider-specific LiteLLM credential parameters."""

    @pytest.fixture
    def service(self):
        from framework.services.tenant_llm_service import TenantLLMService

        svc = TenantLLMService()
        svc.secrets_manager = MagicMock()
        return svc

    async def test_platform_openai_without_managed_secret_defers_to_litellm_environment(self, service):
        service._tenant_uses_custom_keys = AsyncMock(return_value=False)
        service.secrets_manager.get_api_key = AsyncMock(return_value=None)

        resolved = await service.resolve_litellm_credentials("tenant-a", "openai/gpt-5.4-mini")

        assert resolved.params == {}

    async def test_platform_openai_managed_secret_is_explicit_litellm_key(self, service):
        service._tenant_uses_custom_keys = AsyncMock(return_value=False)
        service.secrets_manager.get_api_key = AsyncMock(return_value="sk-managed-platform")

        resolved = await service.resolve_litellm_credentials("tenant-a", "openai/gpt-5.4-mini")

        assert resolved.params == {"api_key": "sk-managed-platform"}

    async def test_platform_openrouter_uses_canonical_key_and_request_metadata(self, service, monkeypatch):
        service._tenant_uses_custom_keys = AsyncMock(return_value=False)
        service.secrets_manager.get_api_key = AsyncMock(return_value="sk-managed-openrouter")
        monkeypatch.setenv("OPENROUTER_API_BASE", "https://openrouter.example/api/v1")
        monkeypatch.setenv("OR_SITE_URL", "https://agentflow.example")
        monkeypatch.setenv("OR_APP_NAME", "AgentFlow")

        resolved = await service.resolve_litellm_credentials(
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

    async def test_bedrock_byo_api_key_auth_returns_region_and_api_key(self, service):
        from framework.services.tenant_llm_service import BEDROCK_AUTH_MODE_API_KEY, BedrockCredentialPayload

        service._tenant_uses_custom_keys = AsyncMock(return_value=True)
        service._get_tenant_bedrock_credentials = AsyncMock(
            return_value=BedrockCredentialPayload(
                auth_mode=BEDROCK_AUTH_MODE_API_KEY,
                aws_region="us-east-1",
                api_key="bedrock-api-key",
            )
        )

        resolved = await service.resolve_litellm_credentials(
            "tenant-a",
            "bedrock/anthropic.claude-3-5-haiku-20241022-v1:0",
        )

        assert resolved.params == {"aws_region_name": "us-east-1", "api_key": "bedrock-api-key"}

    async def test_bedrock_byo_aws_credentials_return_aws_fields(self, service):
        from framework.services.tenant_llm_service import BEDROCK_AUTH_MODE_AWS_CREDENTIALS, BedrockCredentialPayload

        service._tenant_uses_custom_keys = AsyncMock(return_value=True)
        service._get_tenant_bedrock_credentials = AsyncMock(
            return_value=BedrockCredentialPayload(
                auth_mode=BEDROCK_AUTH_MODE_AWS_CREDENTIALS,
                aws_region="us-west-2",
                aws_access_key_id="AKIATEST",
                aws_secret_access_key="secret-test",
                aws_session_token="session-test",
            )
        )

        resolved = await service.resolve_litellm_credentials(
            "tenant-a",
            "bedrock/anthropic.claude-3-5-haiku-20241022-v1:0",
        )

        assert resolved.params == {
            "aws_region_name": "us-west-2",
            "aws_access_key_id": "AKIATEST",
            "aws_secret_access_key": "secret-test",
            "aws_session_token": "session-test",
        }

    def test_bedrock_foundation_model_discovery_filters_and_prefixes_model_ids(self, service, monkeypatch):
        from framework.services.tenant_llm_service import BEDROCK_AUTH_MODE_AWS_CREDENTIALS, BedrockCredentialPayload

        captured_client_kwargs = {}

        class FakeBedrockClient:
            def list_foundation_models(self):
                return {
                    "modelSummaries": [
                        {
                            "modelId": "anthropic.claude-3-5-haiku-20241022-v1:0",
                            "modelName": "Claude 3.5 Haiku",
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

        monkeypatch.setattr("framework.services.bedrock_llm.boto3.client", fake_boto3_client)

        models = service._bedrock_discovery._discover_bedrock_foundation_models_sync(
            BedrockCredentialPayload(
                auth_mode=BEDROCK_AUTH_MODE_AWS_CREDENTIALS,
                aws_region="us-west-2",
                aws_access_key_id="AKIATEST",
                aws_secret_access_key="secret-test",
                aws_session_token="session-test",
            )
        )

        assert captured_client_kwargs == {
            "service_name": "bedrock",
            "region_name": "us-west-2",
            "aws_access_key_id": "AKIATEST",
            "aws_secret_access_key": "secret-test",
            "aws_session_token": "session-test",
        }
        assert [model.id for model in models] == ["bedrock/anthropic.claude-3-5-haiku-20241022-v1:0"]

    def test_bedrock_foundation_model_discovery_rejects_malformed_modalities(self, service, monkeypatch):
        from framework.services.tenant_llm_service import BEDROCK_AUTH_MODE_AWS_CREDENTIALS, BedrockCredentialPayload

        class FakeBedrockClient:
            def list_foundation_models(self):
                return {
                    "modelSummaries": [
                        {
                            "modelId": "anthropic.claude-3-5-haiku-20241022-v1:0",
                            "modelName": "Claude 3.5 Haiku",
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
            "framework.services.bedrock_llm.boto3.client",
            lambda *_args, **_kwargs: FakeBedrockClient(),
        )

        with pytest.raises(ValueError, match="outputModalities must be a list"):
            service._bedrock_discovery._discover_bedrock_foundation_models_sync(
                BedrockCredentialPayload(
                    auth_mode=BEDROCK_AUTH_MODE_AWS_CREDENTIALS,
                    aws_region="us-west-2",
                    aws_access_key_id="AKIATEST",
                    aws_secret_access_key="secret-test",
                )
            )

    async def test_discover_tenant_bedrock_models_requires_saved_credentials(self, service):
        service._get_tenant_bedrock_credentials = AsyncMock(return_value=None)

        with pytest.raises(ValueError, match="Stored Bedrock credentials are required"):
            await service.discover_tenant_bedrock_models("tenant-a", refresh=True)

    async def test_save_bedrock_credentials_requires_successful_model_discovery(self, service):
        from framework.services.tenant_llm_service import BEDROCK_AUTH_MODE_AWS_CREDENTIALS

        service.discover_bedrock_models_from_payload = AsyncMock(
            side_effect=ValueError("Bedrock model discovery failed for AWS credentials.")
        )

        with pytest.raises(ValueError, match="Bedrock model discovery failed"):
            await service.save_bedrock_credentials(
                "tenant-a",
                auth_mode=BEDROCK_AUTH_MODE_AWS_CREDENTIALS,
                aws_region="us-west-2",
                aws_access_key_id="AKIATEST",
                aws_secret_access_key="secret-test",
                user_id="auth0|user",
                allowed_models=["bedrock/anthropic.claude-3-5-haiku-20241022-v1:0"],
            )

    async def test_save_bedrock_credentials_rejects_whitespace_structured_fields(self, service):
        from framework.services.tenant_llm_service import BEDROCK_AUTH_MODE_API_KEY

        service.discover_bedrock_models_from_payload = AsyncMock(return_value=[])

        with pytest.raises(ValueError, match="auth_mode cannot include"):
            await service.save_bedrock_credentials(
                "tenant-a",
                auth_mode=f" {BEDROCK_AUTH_MODE_API_KEY}",
                aws_region="us-east-1",
                api_key="bedrock-api-key",
                user_id="auth0|user",
            )

        with pytest.raises(ValueError, match="api_key cannot include"):
            await service.save_bedrock_credentials(
                "tenant-a",
                auth_mode=BEDROCK_AUTH_MODE_API_KEY,
                aws_region="us-east-1",
                api_key=" bedrock-api-key",
                user_id="auth0|user",
            )

        service.discover_bedrock_models_from_payload.assert_not_awaited()


# ============================================================================
# C. resolve_tenant_api_key() module-level helper
# ============================================================================


class TestResolveTenantApiKeyModuleLevel:
    """Test the module-level resolve_tenant_api_key() function."""

    async def test_none_tenant_returns_none_without_singleton(self):
        """None tenant_id -> returns None immediately, never touches the service."""
        from framework.services.tenant_llm_service import resolve_tenant_api_key

        result = await resolve_tenant_api_key(None, "openai/gpt-4o")
        assert result is None

    async def test_delegates_to_singleton(self):
        """Non-None tenant_id delegates to get_tenant_llm_service().resolve_api_key()."""
        from framework.services.tenant_llm_service import resolve_tenant_api_key

        mock_service = MagicMock()
        mock_service.resolve_api_key = AsyncMock(return_value="sk-resolved")

        with patch("framework.services.tenant_llm_service.get_tenant_llm_service", return_value=mock_service):
            result = await resolve_tenant_api_key("tenant-123", "anthropic/claude-sonnet-4-20250514")

        assert result == "sk-resolved"
        mock_service.resolve_api_key.assert_awaited_once_with("tenant-123", "anthropic/claude-sonnet-4-20250514")


# ============================================================================
# D. Key caching in TenantLLMService
# ============================================================================


class TestKeyCaching:
    """Verify _get_tenant_key caching behaviour (TTL, invalidation, None caching)."""

    @pytest.fixture
    def service(self):
        from framework.services.tenant_llm_service import TenantLLMService

        svc = TenantLLMService()
        svc.secrets_manager = MagicMock()
        return svc

    async def test_first_call_hits_db_second_returns_cached(self, service):
        """First _get_tenant_key call delegates to DB; second call returns cache."""
        service._fetch_and_decrypt_tenant_key = AsyncMock(return_value="sk-decrypted")

        first = await service._get_tenant_key("t1", "openai")
        second = await service._get_tenant_key("t1", "openai")

        assert first == "sk-decrypted"
        assert second == "sk-decrypted"
        # Only one DB call
        assert service._fetch_and_decrypt_tenant_key.await_count == 1

    async def test_cache_expires_after_ttl(self, service):
        """After TTL, _get_tenant_key re-fetches from DB."""
        service._fetch_and_decrypt_tenant_key = AsyncMock(return_value="sk-v1")

        await service._get_tenant_key("t1", "openai")
        assert service._fetch_and_decrypt_tenant_key.await_count == 1

        # Expire the cache by backdating the expiry timestamp
        cache_key = ("t1", "openai")
        value, _ = service._key_cache[cache_key]
        service._key_cache[cache_key] = (value, time.monotonic() - 1)

        service._fetch_and_decrypt_tenant_key.return_value = "sk-v2"
        result = await service._get_tenant_key("t1", "openai")
        assert result == "sk-v2"
        assert service._fetch_and_decrypt_tenant_key.await_count == 2

    async def test_save_tenant_key_invalidates_cache(self, service):
        """save_tenant_key pops the cached entry for (tenant_id, provider)."""
        # Pre-populate the cache
        service._key_cache[("t1", "openai")] = ("sk-old", time.monotonic() + 999)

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

        service._get_encryption = MagicMock()
        service._get_encryption.return_value.encrypt.return_value = "encrypted-value"
        service._lock_model_policy_state_in_session = AsyncMock(
            return_value=SimpleNamespace(
                mode="platform",
                disabled_providers=frozenset(),
                enabled_models=frozenset(),
                disabled_models=frozenset(),
            )
        )

        with patch("framework.services.tenant_llm_service.get_database", AsyncMock(return_value=mock_db)):
            await service.save_tenant_key("t1", "openai", "sk-new", "user-1")

        # The decrypted key cache should be invalidated.
        assert ("t1", "openai") not in service._key_cache

    async def test_save_tenant_key_integrity_retry_uses_byo_policy_gate(self, service):
        """Concurrent insert recovery must not bypass BYO readiness validation."""
        mock_session = MagicMock()
        select_new_result = MagicMock()
        select_new_result.scalar_one_or_none.return_value = None
        select_existing_result = MagicMock()
        existing_config = SimpleNamespace(provider="openai")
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
        service._get_encryption = MagicMock()
        service._get_encryption.return_value.encrypt.return_value = "encrypted-value"
        service._lock_model_policy_state_in_session = AsyncMock(
            return_value=SimpleNamespace(
                mode="platform",
                disabled_providers=frozenset(),
                enabled_models=frozenset(),
                disabled_models=frozenset(),
            )
        )
        service._apply_byo_mode_if_policy_ready_in_session = AsyncMock()
        service._set_tenant_uses_custom_keys_in_session = AsyncMock()

        with patch("framework.services.tenant_llm_service.get_database", AsyncMock(return_value=mock_db)):
            await service.save_tenant_key("t1", "openai", "sk-new", "user-1")

        assert service._apply_byo_mode_if_policy_ready_in_session.await_count == 2
        assert service._lock_model_policy_state_in_session.await_count == 2
        service._set_tenant_uses_custom_keys_in_session.assert_not_awaited()

    async def test_delete_tenant_key_invalidates_cache(self, service):
        """delete_tenant_key pops cached entries for the deleted config's tenant+provider."""
        service._key_cache[("t1", "openai")] = ("sk-cached", time.monotonic() + 999)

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
        service._lock_model_policy_state_in_session = AsyncMock(
            return_value=SimpleNamespace(
                mode="platform",
                disabled_providers=frozenset(),
                enabled_models=frozenset(),
                disabled_models=frozenset(),
            )
        )

        with patch("framework.services.tenant_llm_service.get_database", AsyncMock(return_value=mock_db)):
            deleted = await service.delete_tenant_key("t1", "cfg-uuid", "user-1")

        assert deleted is True
        service._lock_model_policy_state_in_session.assert_awaited_once_with(mock_session)
        assert ("t1", "openai") not in service._key_cache

    async def test_none_result_is_cached(self, service):
        """Unconfigured providers (None) are also cached to avoid repeated DB hits."""
        service._fetch_and_decrypt_tenant_key = AsyncMock(return_value=None)

        first = await service._get_tenant_key("t1", "xai")
        second = await service._get_tenant_key("t1", "xai")

        assert first is None
        assert second is None
        # Only one DB call despite two _get_tenant_key calls
        assert service._fetch_and_decrypt_tenant_key.await_count == 1


# ============================================================================
# E. Auto-resolve tenant_id from ContextVar in LLM service
# ============================================================================


class _BudgetSentinel(RuntimeError):
    """Sentinel exception to short-circuit after budget check, capturing the resolved tenant_id."""

    def __init__(self, tenant_id):
        self.resolved_tenant_id = tenant_id
        super().__init__("sentinel")


async def _pass_through_resolved_model(_tenant_id, model, **_kwargs):
    return SimpleNamespace(model=model)


class TestAutoResolveTenantId:
    """
    Verify that create_chat_completion and create_response auto-resolve
    tenant_id from the ContextVar when not explicitly provided.

    Strategy: mock budget admission to raise a sentinel exception that
    captures the tenant_id argument.  This lets us inspect the resolved
    value without needing to mock the entire LLM call chain.
    """

    @pytest.fixture(autouse=True)
    def _clear_ctx(self):
        clear_context()
        yield
        clear_context()

    @pytest.fixture(autouse=True)
    def _patch_tenant_lookups(self):
        """Keep the pre-admission work off the tenant database.

        `create_chat_completion` and `create_response` both resolve the tenant's
        model and then its credentials before reaching budget admission, and
        both of those read the tenant database. Patching them leaves admission
        as the first thing the resolved tenant id reaches, which is what these
        tests observe."""

        # Mirrors _GovernedCredentials: a credentials object exposing empty
        # provider params, and a reservation bundle holding nothing.
        _no_credentials = SimpleNamespace(
            credentials=SimpleNamespace(params={}),
            budget_reservations=SimpleNamespace(has_reservations=False),
        )

        with (
            patch(
                "framework.llm.litellm_service.resolve_tenant_model",
                new_callable=AsyncMock,
                side_effect=_pass_through_resolved_model,
            ),
            patch(
                "framework.llm.litellm_service._resolve_litellm_credentials_with_governance",
                new_callable=AsyncMock,
                return_value=_no_credentials,
            ),
        ):
            yield

    @staticmethod
    def _budget_spy(*, tenant_id=None, **_kwargs):
        raise _BudgetSentinel(tenant_id)

    @staticmethod
    def _make_litellm_service():
        from framework.llm.litellm_service import LiteLLMService

        svc = LiteLLMService.__new__(LiteLLMService)
        svc.default_model = "openai/gpt-5.4-mini"
        svc.request_timeout = 60
        svc.enable_cost_tracking = True
        # Bypassing __init__ skips the concurrency limiter the completion path
        # enters once a request is admitted.
        svc._llm_semaphore = asyncio.Semaphore(1)
        return svc

    async def test_auto_resolve_from_context_var_chat(self):
        """create_chat_completion auto-resolves tenant_id from ContextVar."""
        svc = self._make_litellm_service()
        current_tenant_id.set("ctx-tenant-42")

        with (
            # Budget admission is the first thing a resolved tenant reaches,
            # which makes it the observation point for what was resolved.
            patch(
                "framework.llm.litellm_service._prepare_provider_budget_attempt",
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
            # Budget admission is the first thing a resolved tenant reaches,
            # which makes it the observation point for what was resolved.
            patch(
                "framework.llm.litellm_service._prepare_provider_budget_attempt",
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
            # Budget admission is the first thing a resolved tenant reaches,
            # which makes it the observation point for what was resolved.
            patch(
                "framework.llm.litellm_service._prepare_provider_budget_attempt",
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

    async def test_no_tenant_context_resolves_none(self):
        """When both tenant_id param and ContextVar are None, budget receives None."""
        svc = self._make_litellm_service()
        # ContextVar is None by default (cleared in fixture)

        with (
            # Budget admission is the first thing a resolved tenant reaches,
            # which makes it the observation point for what was resolved.
            patch(
                "framework.llm.litellm_service._prepare_provider_budget_attempt",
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

        assert exc_info.value.resolved_tenant_id is None


# ============================================================================
# F. Error propagation in embedder and reranker
# ============================================================================


class TestEmbedderErrorPropagation:
    """RuntimeError from resolve_tenant_api_key must propagate through the embedder."""

    @pytest.fixture(autouse=True)
    def _clear_ctx(self):
        clear_context()
        yield
        clear_context()

    async def test_runtime_error_propagates_through_embed_documents(self):
        from framework.knowledge.embedders.litellm_embedder import LiteLLMEmbedder

        embedder = LiteLLMEmbedder(model="openai/text-embedding-3-small")
        current_tenant_id.set("byok-tenant")

        with (
            patch(
                "framework.knowledge.embedders.litellm_embedder.prepare_provider_budget_attempt_with_reservation",
                new_callable=AsyncMock,
            ),
            patch(
                "framework.knowledge.embedders.litellm_embedder.resolve_tenant_api_key",
                new_callable=AsyncMock,
                side_effect=RuntimeError("No key for provider 'openai'"),
            ),
            patch(
                "framework.knowledge.embedders.litellm_embedder.resolve_tenant_model",
                new_callable=AsyncMock,
                side_effect=_pass_through_resolved_model,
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
                "framework.knowledge.embedders.litellm_embedder.prepare_provider_budget_attempt_with_reservation",
                new_callable=AsyncMock,
            ),
            patch(
                "framework.knowledge.embedders.litellm_embedder.resolve_tenant_api_key",
                new_callable=AsyncMock,
                side_effect=RuntimeError("No key for provider 'openai'"),
            ),
            patch(
                "framework.knowledge.embedders.litellm_embedder.resolve_tenant_model",
                new_callable=AsyncMock,
                side_effect=_pass_through_resolved_model,
            ),
            pytest.raises(RuntimeError, match="No key for provider"),
        ):
            await embedder.embed_query("some query")

    async def test_non_runtime_error_wrapped_in_embed_documents(self, admitted_budget_context):
        """Non-RuntimeError exceptions are caught and wrapped in RuntimeError."""
        from framework.knowledge.embedders.litellm_embedder import LiteLLMEmbedder

        embedder = LiteLLMEmbedder(model="openai/text-embedding-3-small")
        current_tenant_id.set("some-tenant")

        with (
            patch(
                "framework.knowledge.embedders.litellm_embedder.prepare_provider_budget_attempt_with_reservation",
                new_callable=AsyncMock,
            ),
            patch(
                "framework.knowledge.embedders.litellm_embedder.resolve_tenant_api_key",
                new_callable=AsyncMock,
                return_value=None,
            ),
            patch(
                "framework.knowledge.embedders.litellm_embedder.resolve_tenant_model",
                new_callable=AsyncMock,
                side_effect=_pass_through_resolved_model,
            ),
            patch("litellm.aembedding", new_callable=AsyncMock, side_effect=ConnectionError("network error")),
            pytest.raises(RuntimeError, match="Failed to generate embeddings"),
        ):
            await embedder.embed_documents(["some text"])

    async def test_non_runtime_error_wrapped_in_embed_query(self, admitted_budget_context):
        """Non-RuntimeError in embed_query is caught and wrapped."""
        from framework.knowledge.embedders.litellm_embedder import LiteLLMEmbedder

        embedder = LiteLLMEmbedder(model="openai/text-embedding-3-small")
        current_tenant_id.set("some-tenant")

        with (
            patch(
                "framework.knowledge.embedders.litellm_embedder.prepare_provider_budget_attempt_with_reservation",
                new_callable=AsyncMock,
            ),
            patch(
                "framework.knowledge.embedders.litellm_embedder.resolve_tenant_api_key",
                new_callable=AsyncMock,
                return_value=None,
            ),
            patch(
                "framework.knowledge.embedders.litellm_embedder.resolve_tenant_model",
                new_callable=AsyncMock,
                side_effect=_pass_through_resolved_model,
            ),
            patch("litellm.aembedding", new_callable=AsyncMock, side_effect=ConnectionError("network error")),
            pytest.raises(RuntimeError, match="Failed to embed query"),
        ):
            await embedder.embed_query("some query")


class TestRerankerErrorPropagation:
    """RuntimeError from resolve_tenant_api_key must propagate through the reranker."""

    @pytest.fixture(autouse=True)
    def _clear_ctx(self):
        clear_context()
        yield
        clear_context()

    def _make_documents(self, n: int = 3):
        from framework.knowledge.base.document import Document

        return [Document(content=f"Document {i} content") for i in range(n)]

    async def test_runtime_error_propagates_through_rerank(self):
        from framework.knowledge.rerankers.litellm_reranker import LiteLLMReranker

        reranker = LiteLLMReranker(model="cohere/rerank-english-v3.0")
        docs = self._make_documents()
        current_tenant_id.set("byok-tenant")

        with (
            patch(
                "framework.knowledge.rerankers.litellm_reranker.prepare_provider_budget_attempt_with_reservation",
                new=AsyncMock(return_value=None),
            ),
            patch(
                "framework.knowledge.rerankers.litellm_reranker.resolve_tenant_api_key",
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

    async def test_arerank_failure_raises(self, admitted_budget_context):
        """Reranker API failures propagate so misconfigured rerank models surface."""
        from framework.knowledge.rerankers import litellm_reranker as reranker_module
        from framework.knowledge.rerankers.litellm_reranker import LiteLLMReranker

        reranker = LiteLLMReranker(model="cohere/rerank-english-v3.0", top_n=2)
        docs = self._make_documents(5)
        current_tenant_id.set("some-tenant")
        log_warning = MagicMock()

        with (
            patch(
                "framework.knowledge.rerankers.litellm_reranker.prepare_provider_budget_attempt_with_reservation",
                new=AsyncMock(return_value=None),
            ),
            patch(
                "framework.knowledge.rerankers.litellm_reranker.resolve_tenant_api_key",
                new_callable=AsyncMock,
                return_value=None,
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
    """Budget admission runs before the provider call and refusals propagate."""

    @pytest.fixture(autouse=True)
    def _clear_ctx(self):
        clear_context()
        yield
        clear_context()

    @pytest.fixture(autouse=True)
    def _patch_resolve_tenant_model(self):
        """Default tenant-model resolution to identity so the embedder /
        reranker don't hit the tenant DB during these unit tests.

        Both the embedder and the reranker import ``resolve_tenant_model``
        at module level, so the local reference is captured at import time
        and source-module patches are invisible to them. Patch each
        consumer site so individual tests don't have to."""

        async def _identity(_tenant_id, model, **_kwargs):
            return SimpleNamespace(model=model)

        with (
            patch(
                "framework.knowledge.rerankers.litellm_reranker.resolve_tenant_model",
                new_callable=AsyncMock,
                side_effect=_identity,
            ),
            patch(
                "framework.knowledge.embedders.litellm_embedder.resolve_tenant_model",
                new_callable=AsyncMock,
                side_effect=_identity,
            ),
            # The key lookup reaches the tenant database on the same call path
            # and would otherwise raise before the assertion under test.
            patch(
                "framework.knowledge.rerankers.litellm_reranker.resolve_tenant_api_key",
                new_callable=AsyncMock,
                return_value=None,
            ),
            patch(
                "framework.knowledge.embedders.litellm_embedder.resolve_tenant_api_key",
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
                "framework.knowledge.embedders.litellm_embedder.prepare_provider_budget_attempt_with_reservation",
                new_callable=AsyncMock,
                return_value=None,
            ) as mock_budget,
            patch(
                "framework.knowledge.embedders.litellm_embedder.resolve_tenant_api_key",
                new_callable=AsyncMock,
                return_value=None,
            ),
            patch(
                "framework.knowledge.embedders.litellm_embedder.resolve_tenant_model",
                new_callable=AsyncMock,
                side_effect=_pass_through_resolved_model,
            ),
            patch("litellm.aembedding", new_callable=AsyncMock, return_value=mock_embedding_response),
        ):
            await embedder.embed_documents(["test doc"])
            # Budget admission replaced the tenant-capacity reservation as the
            # gate every outbound provider attempt passes through.
            mock_budget.assert_awaited_once()

    async def test_embed_query_calls_budget_check(self):
        from framework.knowledge.embedders.litellm_embedder import LiteLLMEmbedder

        embedder = LiteLLMEmbedder(model="openai/text-embedding-3-small")
        current_tenant_id.set("budget-tenant")

        mock_embedding_response = MagicMock()
        mock_embedding_response.data = [{"embedding": [0.1, 0.2, 0.3]}]

        with (
            patch(
                "framework.knowledge.embedders.litellm_embedder.prepare_provider_budget_attempt_with_reservation",
                new_callable=AsyncMock,
                return_value=None,
            ) as mock_budget,
            patch(
                "framework.knowledge.embedders.litellm_embedder.resolve_tenant_api_key",
                new_callable=AsyncMock,
                return_value=None,
            ),
            patch(
                "framework.knowledge.embedders.litellm_embedder.resolve_tenant_model",
                new_callable=AsyncMock,
                side_effect=_pass_through_resolved_model,
            ),
            patch("litellm.aembedding", new_callable=AsyncMock, return_value=mock_embedding_response),
        ):
            await embedder.embed_query("test query")
            # Budget admission replaced the tenant-capacity reservation as the
            # gate every outbound provider attempt passes through.
            mock_budget.assert_awaited_once()

    async def test_rerank_calls_budget_check(self):
        from framework.knowledge.base.document import Document
        from framework.knowledge.rerankers.litellm_reranker import LiteLLMReranker

        reranker = LiteLLMReranker(model="cohere/rerank-english-v3.0")
        docs = [Document(content="doc 1"), Document(content="doc 2")]
        current_tenant_id.set("budget-tenant")

        mock_rerank_response = MagicMock()
        mock_rerank_response.results = [
            SimpleNamespace(index=0, relevance_score=0.9),
            SimpleNamespace(index=1, relevance_score=0.7),
        ]

        with (
            patch(
                "framework.knowledge.rerankers.litellm_reranker.prepare_provider_budget_attempt_with_reservation",
                new_callable=AsyncMock,
                return_value=None,
            ) as mock_budget,
            patch(
                "framework.knowledge.rerankers.litellm_reranker.resolve_tenant_api_key",
                new_callable=AsyncMock,
                return_value=None,
            ),
            patch(
                "framework.knowledge.rerankers.litellm_reranker.resolve_tenant_model",
                new_callable=AsyncMock,
                side_effect=_pass_through_resolved_model,
            ),
            patch("litellm.arerank", new_callable=AsyncMock, return_value=mock_rerank_response),
        ):
            await reranker.rerank("query", docs)
            # Budget admission replaced the tenant-capacity reservation as the
            # gate every outbound provider attempt passes through.
            mock_budget.assert_awaited_once()

    async def test_budget_exceeded_propagates_through_embed_documents(self):
        from framework.knowledge.embedders.litellm_embedder import LiteLLMEmbedder

        embedder = LiteLLMEmbedder(model="openai/text-embedding-3-small")
        current_tenant_id.set("over-budget-tenant")

        with (
            # A refused admission must abort the call rather than reach the
            # provider; the reservation is what a hard stop refuses.
            patch(
                "framework.knowledge.embedders.litellm_embedder.prepare_provider_budget_attempt_with_reservation",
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
            # A refused admission must abort the call rather than reach the
            # provider; the reservation is what a hard stop refuses.
            patch(
                "framework.knowledge.embedders.litellm_embedder.prepare_provider_budget_attempt_with_reservation",
                new_callable=AsyncMock,
                side_effect=RuntimeError("budget exceeded"),
            ),
            pytest.raises(RuntimeError, match="budget exceeded"),
        ):
            await embedder.embed_query("test")

    async def test_budget_exceeded_propagates_through_rerank(self):
        from framework.knowledge.base.document import Document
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
            # A refused admission must abort the call rather than reach the
            # provider; the reservation is what a hard stop refuses.
            patch(
                "framework.knowledge.rerankers.litellm_reranker.prepare_provider_budget_attempt_with_reservation",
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
