from __future__ import annotations

import contextlib
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from framework.context.tool_context import clear_context, current_tenant_id
from framework.database.connection import set_current_tenant
from framework.integrations.credentials import (
    CredentialFallbackPolicy,
    CredentialKind,
    CredentialSource,
)
from framework.services.tenant_external_api_key_service import (
    INTEGRATION_SPECS,
    INTEGRATION_STATUS_CONFIGURED,
    TenantExternalApiKeyService,
    integration_location_for_key_id,
    key_id_for_field,
    normalize_external_api_key_provider,
    resolve_external_api_key,
)

pytestmark = [pytest.mark.unit, pytest.mark.fast]


@pytest.fixture(autouse=True)
def _clear_context():
    clear_context()
    yield
    clear_context()


# ---------------------------------------------------------------------------
# resolve_api_key resolution semantics
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_resolve_api_key_prefers_tenant_key_over_platform_env(monkeypatch):
    service = TenantExternalApiKeyService()
    service._get_tenant_key = AsyncMock(return_value="tenant-pplx")
    monkeypatch.setenv("PERPLEXITY_API_KEY", "platform-pplx")

    resolved = await service.resolve_api_key("tenant-a", "perplexity")

    assert resolved == "tenant-pplx"
    service._get_tenant_key.assert_awaited_once_with("tenant-a", "perplexity")


@pytest.mark.asyncio
async def test_resolve_api_key_falls_back_to_platform_env_when_tenant_key_missing(monkeypatch):
    service = TenantExternalApiKeyService()
    service._get_tenant_key = AsyncMock(return_value=None)
    monkeypatch.setenv("X_BEARER_TOKEN", "platform-x")

    resolved = await service.resolve_api_key("tenant-a", "x")

    assert resolved == "platform-x"
    service._get_tenant_key.assert_awaited_once_with("tenant-a", "x_bearer_token")


@pytest.mark.asyncio
async def test_resolve_api_key_does_not_fall_back_when_tenant_key_lookup_fails(monkeypatch):
    service = TenantExternalApiKeyService()
    service._get_tenant_key = AsyncMock(side_effect=RuntimeError("tenant key cannot be decrypted"))
    monkeypatch.setenv("PERPLEXITY_API_KEY", "platform-pplx")

    with pytest.raises(RuntimeError, match="tenant key cannot be decrypted"):
        await service.resolve_api_key("tenant-a", "perplexity")

    service._get_tenant_key.assert_awaited_once_with("tenant-a", "perplexity")


@pytest.mark.asyncio
async def test_resolve_api_key_uses_platform_env_without_tenant(monkeypatch):
    service = TenantExternalApiKeyService()
    service._get_tenant_key = AsyncMock()
    monkeypatch.setenv("THEIRSTACK_API_KEY", "platform-theirstack")

    resolved = await service.resolve_api_key(None, "theirstack")

    assert resolved == "platform-theirstack"
    service._get_tenant_key.assert_not_awaited()


@pytest.mark.asyncio
async def test_resolve_api_key_resolves_reddit_field_key_id(monkeypatch):
    service = TenantExternalApiKeyService()
    service._get_tenant_key = AsyncMock(return_value="tenant-reddit-secret")
    monkeypatch.setenv("REDDIT_CLIENT_SECRET", "platform-reddit-secret")

    resolved = await service.resolve_api_key("tenant-a", "reddit_client_secret")

    assert resolved == "tenant-reddit-secret"
    service._get_tenant_key.assert_awaited_once_with("tenant-a", "reddit_client_secret")


@pytest.mark.asyncio
async def test_resolve_api_key_credential_reports_tenant_source_over_platform(monkeypatch):
    service = TenantExternalApiKeyService()
    service._get_tenant_key = AsyncMock(return_value="tenant-pplx")
    monkeypatch.setenv("PERPLEXITY_API_KEY", "platform-pplx")

    resolved = await service.resolve_api_key_credential("tenant-a", "perplexity")

    assert resolved.kind is CredentialKind.API_KEY
    assert resolved.provider_id == "perplexity"
    assert resolved.integration_id == "perplexity"
    assert resolved.field_id == "api_key"
    assert resolved.source is CredentialSource.TENANT
    assert resolved.fallback_policy is CredentialFallbackPolicy.TENANT_THEN_PLATFORM
    assert resolved.platform_env_var is None
    assert resolved.secret_value == "tenant-pplx"
    assert resolved.public_metadata() == {
        "kind": "api_key",
        "provider_id": "perplexity",
        "integration_id": "perplexity",
        "field_id": "api_key",
        "source": "tenant",
        "configured": True,
        "fallback_policy": "tenant_then_platform",
        "platform_env_var": None,
    }
    assert "tenant-pplx" not in repr(resolved)


@pytest.mark.asyncio
async def test_resolve_api_key_credential_reports_platform_source_when_tenant_missing(monkeypatch):
    service = TenantExternalApiKeyService()
    service._get_tenant_key = AsyncMock(return_value=None)
    monkeypatch.setenv("TWITTER_BEARER_TOKEN", "platform-x")
    monkeypatch.delenv("X_BEARER_TOKEN", raising=False)

    resolved = await service.resolve_api_key_credential("tenant-a", "x")

    assert resolved.provider_id == "x_bearer_token"
    assert resolved.source is CredentialSource.PLATFORM
    assert resolved.platform_env_var == "TWITTER_BEARER_TOKEN"
    assert resolved.secret_value == "platform-x"
    assert resolved.public_metadata()["source"] == "platform"


@pytest.mark.asyncio
async def test_resolve_api_key_credential_reports_missing_source(monkeypatch):
    service = TenantExternalApiKeyService()
    service._get_tenant_key = AsyncMock(return_value=None)
    monkeypatch.delenv("THEIRSTACK_API_KEY", raising=False)

    resolved = await service.resolve_api_key_credential("tenant-a", "theirstack")

    assert resolved.source is CredentialSource.MISSING
    assert resolved.configured is False
    assert resolved.secret_value is None
    assert resolved.public_metadata()["configured"] is False


# ---------------------------------------------------------------------------
# Fail-closed decryption (tenant_integrations storage shape)
# ---------------------------------------------------------------------------


class _TenantKeyQueryResult:
    def __init__(self, row):
        self._row = row

    def scalar_one_or_none(self):
        return self._row


class _TenantKeySession:
    def __init__(self, row):
        self._row = row

    async def __aenter__(self):
        return self

    async def __aexit__(self, _exc_type, _exc, _traceback):
        return False

    async def execute(self, _statement):
        return _TenantKeyQueryResult(self._row)


class _TenantKeyDatabase:
    def __init__(self, row):
        self._row = row

    def async_session_factory(self):
        return _TenantKeySession(self._row)


class _BrokenEncryption:
    def decrypt(self, _encrypted_value):
        raise ValueError("invalid ciphertext")


class _SecretLeakingEncryption:
    def decrypt(self, _encrypted_value):
        raise ValueError("invalid ciphertext for api_key=review-secret-token-1234567890")


@pytest.mark.asyncio
async def test_fetch_tenant_key_decryption_failure_fails_closed(monkeypatch):
    service = TenantExternalApiKeyService()
    service._encryption = _BrokenEncryption()
    # The active tenant_integrations row exposes encrypted_credentials JSONB with a
    # ciphertext for the perplexity field; decryption fails -> fail closed.
    row = SimpleNamespace(
        integration_id="perplexity",
        encrypted_credentials={"api_key": "ciphertext"},
        credentials_metadata={"api_key": {"last_four": "pplx", "fingerprint": "fp"}},
        is_active=True,
        deleted_at=None,
    )

    @contextlib.asynccontextmanager
    async def fake_database_for_tenant(_tenant_id):
        yield _TenantKeyDatabase(row)

    monkeypatch.setenv("PERPLEXITY_API_KEY", "platform-pplx")
    service._database_for_tenant = fake_database_for_tenant

    with pytest.raises(RuntimeError, match="could not be decrypted"):
        await service.resolve_api_key("tenant-a", "perplexity")

    assert service._key_cache == {}


@pytest.mark.asyncio
async def test_fetch_tenant_key_decryption_failure_logs_structured_redacted_context(monkeypatch):
    service = TenantExternalApiKeyService()
    service._encryption = _SecretLeakingEncryption()
    row = SimpleNamespace(
        integration_id="perplexity",
        encrypted_credentials={"api_key": "ciphertext"},
        credentials_metadata={"api_key": {"last_four": "pplx", "fingerprint": "fp"}},
        is_active=True,
        deleted_at=None,
    )

    @contextlib.asynccontextmanager
    async def fake_database_for_tenant(_tenant_id):
        yield _TenantKeyDatabase(row)

    secret = "review-secret-token-1234567890"
    log_error = MagicMock()
    monkeypatch.setenv("PERPLEXITY_API_KEY", "platform-pplx")
    monkeypatch.setattr("framework.services.tenant_external_api_key_service.logger.error", log_error)
    service._database_for_tenant = fake_database_for_tenant

    with pytest.raises(RuntimeError) as exc_info:
        await service.resolve_api_key("tenant-a", "perplexity")

    assert "could not be decrypted" in str(exc_info.value)
    assert secret not in str(exc_info.value)
    log_error.assert_called_once()
    assert log_error.call_args.args == ("Tenant integration credential decryption failed for tenant-a/perplexity",)
    assert log_error.call_args.kwargs["event"] == "tenant_external_api_key.decrypt_failed"
    assert log_error.call_args.kwargs["exc_info"] is True
    log_data = log_error.call_args.kwargs["data"]
    assert log_data == {
        "tenant_id": "tenant-a",
        "key_id": "perplexity",
        "integration_id": "perplexity",
        "field_id": "api_key",
        "error_type": "ValueError",
        "error_message": "invalid ciphertext for api_key=[REDACTED]",
    }
    assert secret not in str(log_data)
    assert service._key_cache == {}


@pytest.mark.asyncio
async def test_fetch_tenant_key_missing_field_falls_back_to_env(monkeypatch):
    service = TenantExternalApiKeyService()
    service._encryption = _BrokenEncryption()
    # Row exists for the reddit integration but the requested field has no
    # ciphertext -> env fallback (no decrypt attempt, no fail-closed).
    row = SimpleNamespace(
        integration_id="reddit",
        encrypted_credentials={"client_id": "ciphertext-id"},
        credentials_metadata={"client_id": {"last_four": "1234", "fingerprint": "fp"}},
        is_active=True,
        deleted_at=None,
    )

    @contextlib.asynccontextmanager
    async def fake_database_for_tenant(_tenant_id):
        yield _TenantKeyDatabase(row)

    monkeypatch.setenv("REDDIT_CLIENT_SECRET", "platform-reddit-secret")
    service._database_for_tenant = fake_database_for_tenant

    resolved = await service.resolve_api_key("tenant-a", "reddit_client_secret")

    assert resolved == "platform-reddit-secret"


@pytest.mark.asyncio
async def test_fetch_tenant_key_malformed_credentials_row_fails_closed(monkeypatch):
    service = TenantExternalApiKeyService()
    service._encryption = _BrokenEncryption()
    row = SimpleNamespace(
        integration_id="perplexity",
        encrypted_credentials=["not", "an", "object"],
        credentials_metadata={"api_key": {"last_four": "pplx", "fingerprint": "fp"}},
        is_active=True,
        deleted_at=None,
    )

    @contextlib.asynccontextmanager
    async def fake_database_for_tenant(_tenant_id):
        yield _TenantKeyDatabase(row)

    monkeypatch.setenv("PERPLEXITY_API_KEY", "platform-pplx")
    service._database_for_tenant = fake_database_for_tenant

    with pytest.raises(RuntimeError, match="malformed credential storage"):
        await service.resolve_api_key("tenant-a", "perplexity")

    assert service._key_cache == {}


@pytest.mark.asyncio
async def test_fetch_tenant_key_malformed_configured_field_fails_closed(monkeypatch):
    service = TenantExternalApiKeyService()
    service._encryption = _BrokenEncryption()
    row = SimpleNamespace(
        integration_id="perplexity",
        encrypted_credentials={"api_key": {"ciphertext": "not-a-string"}},
        credentials_metadata={"api_key": {"last_four": "pplx", "fingerprint": "fp"}},
        is_active=True,
        deleted_at=None,
    )

    @contextlib.asynccontextmanager
    async def fake_database_for_tenant(_tenant_id):
        yield _TenantKeyDatabase(row)

    monkeypatch.setenv("PERPLEXITY_API_KEY", "platform-pplx")
    service._database_for_tenant = fake_database_for_tenant

    with pytest.raises(RuntimeError, match="malformed credential storage"):
        await service.resolve_api_key("tenant-a", "perplexity")

    assert service._key_cache == {}


# ---------------------------------------------------------------------------
# resolve_external_api_key uses tool-context / db tenant
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_resolve_external_api_key_uses_tool_context_tenant():
    service = AsyncMock()
    service.resolve_api_key = AsyncMock(return_value="tenant-key")
    current_tenant_id.set("tenant-a")

    with patch(
        "framework.services.tenant_external_api_key_service.get_tenant_external_api_key_service",
        return_value=service,
    ):
        resolved = await resolve_external_api_key("technology_checker")

    assert resolved == "tenant-key"
    service.resolve_api_key.assert_awaited_once_with("tenant-a", "technology_checker")


@pytest.mark.asyncio
async def test_resolve_external_api_key_falls_back_to_database_tenant_context():
    service = AsyncMock()
    service.resolve_api_key = AsyncMock(return_value="tenant-key")
    set_current_tenant("tenant-b")

    with patch(
        "framework.services.tenant_external_api_key_service.get_tenant_external_api_key_service",
        return_value=service,
    ):
        resolved = await resolve_external_api_key("perplexity")

    assert resolved == "tenant-key"
    service.resolve_api_key.assert_awaited_once_with("tenant-b", "perplexity")


# ---------------------------------------------------------------------------
# Provider / key id normalization
# ---------------------------------------------------------------------------


def test_normalize_external_api_key_provider_rejects_unknown_provider():
    with pytest.raises(ValueError, match="Unsupported external API key provider"):
        normalize_external_api_key_provider("internal_api_token")


def test_normalize_external_api_key_provider_accepts_env_var_style_aliases():
    assert normalize_external_api_key_provider("PERPLEXITY_API_KEY") == "perplexity"
    assert normalize_external_api_key_provider("NEWS_API_KEY") == "newsapi"


def test_normalize_external_api_key_provider_keeps_canonical_key_ids():
    # Aliases collapse onto the canonical underlying key id, not the integration id.
    assert normalize_external_api_key_provider("x") == "x_bearer_token"
    assert normalize_external_api_key_provider("reddit_id") == "reddit_client_id"
    assert normalize_external_api_key_provider("youtube") == "youtube"


# ---------------------------------------------------------------------------
# key_id <-> (integration_id, field_id) mapping incl. reddit grouping
# ---------------------------------------------------------------------------


def test_reddit_fields_group_under_one_integration():
    assert integration_location_for_key_id("reddit_client_id") == ("reddit", "client_id")
    assert integration_location_for_key_id("reddit_client_secret") == ("reddit", "client_secret")
    assert integration_location_for_key_id("reddit_user_agent") == ("reddit", "user_agent")

    assert key_id_for_field("reddit", "client_id") == "reddit_client_id"
    assert key_id_for_field("reddit", "client_secret") == "reddit_client_secret"
    assert key_id_for_field("reddit", "user_agent") == "reddit_user_agent"


def test_single_field_integration_id_equals_key_id():
    for key_id in ("perplexity", "newsapi", "x_bearer_token", "theirstack", "youtube"):
        assert integration_location_for_key_id(key_id) == (key_id, "api_key")
        assert key_id_for_field(key_id, "api_key") == key_id


def test_integration_location_rejects_unmapped_key_id():
    with pytest.raises(ValueError, match="No integration field maps to key id"):
        integration_location_for_key_id("not_a_key")


def test_key_id_for_field_rejects_unknown_integration_and_field():
    with pytest.raises(ValueError, match="Unknown integration id"):
        key_id_for_field("not_an_integration", "api_key")
    with pytest.raises(ValueError, match="has no field"):
        key_id_for_field("perplexity", "client_id")


def test_integration_specs_cover_all_provider_key_ids():
    # Twelve integrations: singles, grouped reddit/alpaca, and managed snowflake/slack manifests.
    assert len(INTEGRATION_SPECS) == 12
    assert "reddit" in INTEGRATION_SPECS
    assert "alpaca" in INTEGRATION_SPECS
    assert "snowflake" in INTEGRATION_SPECS
    assert "slack_agent" in INTEGRATION_SPECS
    assert INTEGRATION_SPECS["snowflake"].fields == ()
    assert INTEGRATION_SPECS["slack_agent"].fields == ()
    assert {field.field_id for field in INTEGRATION_SPECS["reddit"].fields} == {
        "client_id",
        "client_secret",
        "user_agent",
    }
    assert {field.field_id for field in INTEGRATION_SPECS["alpaca"].fields} == {
        "api_key_id",
        "secret_key",
    }


# ---------------------------------------------------------------------------
# save_integration_credentials validation + cache invalidation
# ---------------------------------------------------------------------------


class _RealEncryption:
    """Real round-trip encryption backed by ENCRYPTION_KEY for save/list tests."""

    def __init__(self, env_key: str):
        import os

        os.environ.setdefault("ENCRYPTION_KEY", env_key)
        from framework.utils.encryption import EncryptionService

        self._service = EncryptionService()

    def encrypt(self, plaintext: str) -> str:
        return self._service.encrypt(plaintext)

    def decrypt(self, ciphertext: str) -> str:
        return self._service.decrypt(ciphertext)


class _RecordingSession:
    def __init__(self, existing):
        self._existing = existing
        self.added = []
        self.committed = False

    async def __aenter__(self):
        return self

    async def __aexit__(self, _exc_type, _exc, _traceback):
        return False

    async def execute(self, _statement):
        return _TenantKeyQueryResult(self._existing)

    def add(self, obj):
        self.added.append(obj)

    async def commit(self):
        self.committed = True

    async def refresh(self, _obj):
        return None


class _RecordingDatabase:
    def __init__(self, session):
        self._session = session

    def async_session_factory(self):
        return self._session


@pytest.mark.asyncio
async def test_save_integration_credentials_rejects_unknown_integration():
    service = TenantExternalApiKeyService()
    with pytest.raises(ValueError, match="Unknown integration id"):
        await service.save_integration_credentials(
            tenant_id="tenant-a",
            integration_id="not_an_integration",
            credentials={"api_key": "v"},
            user_id="user-1",
        )


@pytest.mark.asyncio
async def test_save_integration_credentials_rejects_managed_integration():
    service = TenantExternalApiKeyService()
    with pytest.raises(ValueError, match="does not use tenant external API key storage"):
        await service.save_integration_credentials(
            tenant_id="tenant-a",
            integration_id="snowflake",
            credentials={"api_key": "v"},
            user_id="user-1",
        )


@pytest.mark.asyncio
async def test_save_integration_credentials_rejects_unknown_field(monkeypatch):
    monkeypatch.setenv("ENCRYPTION_KEY", "0" * 64)
    service = TenantExternalApiKeyService()
    service._encryption = _RealEncryption("0" * 64)
    with pytest.raises(ValueError, match="has no field"):
        await service.save_integration_credentials(
            tenant_id="tenant-a",
            integration_id="perplexity",
            credentials={"client_id": "v"},
            user_id="user-1",
        )


@pytest.mark.asyncio
async def test_save_integration_credentials_rejects_empty_value(monkeypatch):
    monkeypatch.setenv("ENCRYPTION_KEY", "0" * 64)
    service = TenantExternalApiKeyService()
    service._encryption = _RealEncryption("0" * 64)
    with pytest.raises(ValueError, match="cannot be empty"):
        await service.save_integration_credentials(
            tenant_id="tenant-a",
            integration_id="perplexity",
            credentials={"api_key": "   "},
            user_id="user-1",
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("value", [None, 123, True, {"secret": "value"}])
async def test_save_integration_credentials_rejects_non_string_value(monkeypatch, value):
    monkeypatch.setenv("ENCRYPTION_KEY", "0" * 64)
    service = TenantExternalApiKeyService()
    service._encryption = _RealEncryption("0" * 64)

    with pytest.raises(ValueError, match="cannot be empty"):
        await service.save_integration_credentials(
            tenant_id="tenant-a",
            integration_id="perplexity",
            credentials={"api_key": value},  # type: ignore[arg-type]
            user_id="user-1",
        )


@pytest.mark.asyncio
async def test_save_integration_credentials_replaces_and_invalidates_reddit_cache(monkeypatch):
    monkeypatch.setenv("ENCRYPTION_KEY", "0" * 64)
    service = TenantExternalApiKeyService()
    service._encryption = _RealEncryption("0" * 64)

    # Seed cache entries for every reddit key id; the save must clear them all.
    for key_id in ("reddit_client_id", "reddit_client_secret", "reddit_user_agent", "perplexity"):
        service._key_cache[("tenant-a", key_id)] = ("stale", float("inf"))

    session = _RecordingSession(existing=None)

    @contextlib.asynccontextmanager
    async def fake_database_for_tenant(_tenant_id):
        yield _RecordingDatabase(session)

    service._database_for_tenant = fake_database_for_tenant

    saved = await service.save_integration_credentials(
        tenant_id="tenant-a",
        integration_id="reddit",
        credentials={
            "client_id": "rc-id",
            "client_secret": "rc-secret",
            "user_agent": "rc-agent",
        },
        user_id="user-1",
    )

    assert session.committed is True
    assert saved.status == INTEGRATION_STATUS_CONFIGURED
    assert saved.is_active is True
    assert set(saved.encrypted_credentials) == {"client_id", "client_secret", "user_agent"}
    # Each field stored a non-empty, decryptable ciphertext + metadata last_four.
    assert service._encryption.decrypt(saved.encrypted_credentials["client_secret"]) == "rc-secret"
    assert saved.credentials_metadata["client_id"]["last_four"] == "c-id"

    # All reddit key ids invalidated; the unrelated perplexity entry survives.
    assert ("tenant-a", "reddit_client_id") not in service._key_cache
    assert ("tenant-a", "reddit_client_secret") not in service._key_cache
    assert ("tenant-a", "reddit_user_agent") not in service._key_cache
    assert ("tenant-a", "perplexity") in service._key_cache


# ---------------------------------------------------------------------------
# list_integration_status shape
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_integration_status_reports_tenant_and_platform_sources(monkeypatch):
    # Platform env configured for newsapi only; tenant row configured for perplexity.
    monkeypatch.delenv("PERPLEXITY_API_KEY", raising=False)
    monkeypatch.setenv("NEWSAPI_API_KEY", "platform-news")

    service = TenantExternalApiKeyService()
    perplexity_row = SimpleNamespace(
        integration_id="perplexity",
        encrypted_credentials={"api_key": "ciphertext"},
        credentials_metadata={"api_key": {"last_four": "wxyz", "fingerprint": "fp"}},
        status=INTEGRATION_STATUS_CONFIGURED,
        is_active=True,
        last_tested_at=None,
        last_test_error=None,
    )
    service._load_integration_rows = AsyncMock(return_value={"perplexity": perplexity_row})

    statuses = await service.list_integration_status("tenant-a")
    by_id = {status.integration_id: status for status in statuses}

    # Sorted by integration id, one entry per spec.
    assert [status.integration_id for status in statuses] == sorted(INTEGRATION_SPECS)

    perplexity = by_id["perplexity"]
    assert perplexity.status == INTEGRATION_STATUS_CONFIGURED
    assert perplexity.fields[0].tenant_configured is True
    assert perplexity.fields[0].platform_configured is False
    assert perplexity.fields[0].last_four == "wxyz"

    newsapi = by_id["newsapi"]
    assert newsapi.fields[0].tenant_configured is False
    assert newsapi.fields[0].platform_configured is True
    assert newsapi.fields[0].last_four is None

    reddit = by_id["reddit"]
    assert len(reddit.fields) == 3
    assert all(field.tenant_configured is False for field in reddit.fields)


@pytest.mark.asyncio
async def test_list_integration_status_without_tenant_is_all_unconfigured(monkeypatch):
    for spec in INTEGRATION_SPECS.values():
        for field in spec.fields:
            for env_var in field.env_vars:
                monkeypatch.delenv(env_var, raising=False)

    service = TenantExternalApiKeyService()
    statuses = await service.list_integration_status(None)

    assert {status.integration_id for status in statuses} == set(INTEGRATION_SPECS)
    for status in statuses:
        assert status.is_active is False
        for field in status.fields:
            assert field.tenant_configured is False
            assert field.platform_configured is False
