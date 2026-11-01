from __future__ import annotations

import contextlib
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy.dialects import postgresql

from framework.database.base import CONVERSATION_ORIGIN_TYPES, SLACK_THREAD_ORIGIN_TYPE
from framework.integrations.shared_grants import SharedIntegrationCapabilityGrant, SharedIntegrationGrant
from framework.services.conversation_service import ConversationService
from framework.services.slack_integration_service import (
    SlackAppNotConfiguredError,
    SlackAppSettings,
    SlackInstallationDisabledError,
    SlackInstallationNotFoundError,
    SlackInstallationTokens,
    SlackIntegrationService,
    SlackOAuthRedirectUriError,
    SlackUserEmailMismatchError,
    _resolve_oauth_redirect_uri,
    resolve_slack_dependency_availability,
    resolve_slack_integration_availability,
    slack_thread_origin_id,
    slack_user_emails_match,
)
from framework.tools.integration_dependencies import ToolIntegrationDependency
from framework.utils.encryption import get_encryption_service

pytestmark = [pytest.mark.unit, pytest.mark.fast]


@pytest.mark.asyncio
async def test_get_slack_app_credentials_uses_typed_not_configured_error() -> None:
    service = SlackIntegrationService()
    service._get_slack_app_row = AsyncMock(return_value=None)

    with pytest.raises(SlackAppNotConfiguredError, match="Slack app credentials are not configured"):
        await service.get_app_credentials(tenant_id="tenant-a")


def test_slack_token_encryption_round_trips_without_plaintext(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ENCRYPTION_KEY", "0" * 64)
    get_encryption_service.cache_clear()
    try:
        service = SlackIntegrationService()

        encrypted = service._encrypt_token("xoxb-secret-token")

        assert encrypted is not None
        assert encrypted != "xoxb-secret-token"
        assert "xoxb-secret-token" not in encrypted
        assert service._decrypt_token(encrypted, field_name="bot token") == "xoxb-secret-token"
        assert service._decrypt_token(None, field_name="user token") is None
    finally:
        get_encryption_service.cache_clear()


def test_slack_metadata_sanitization_removes_tokens_and_webhook_urls() -> None:
    from framework.services.slack_integration_service import _sanitize_slack_metadata

    sanitized = _sanitize_slack_metadata(
        {
            "access_token": "xoxb-secret",
            "team": {"id": "T123"},
            "incoming_webhook": {
                "url": "https://hooks.slack.com/services/secret",
                "channel": "#general",
            },
            "authed_user": {"id": "U123", "access_token": "xoxp-secret"},
        }
    )

    assert sanitized == {
        "team": {"id": "T123"},
        "incoming_webhook": {"channel": "#general"},
        "authed_user": {"id": "U123"},
    }


def test_slack_oauth_redirect_uri_validation_accepts_safe_urls() -> None:
    assert _resolve_oauth_redirect_uri(None) is None
    assert _resolve_oauth_redirect_uri("https://app.example.com/slack/callback") == (
        "https://app.example.com/slack/callback"
    )
    assert _resolve_oauth_redirect_uri("http://localhost:8080/settings/tools/slack/callback") == (
        "http://localhost:8080/settings/tools/slack/callback"
    )


@pytest.mark.parametrize(
    ("redirect_uri", "message"),
    [
        ("javascript:alert(1)", "redirect_uri must use http or https"),
        ("http://app.example.com/slack/callback", "redirect_uri must use https"),
        ("https://user:secret@app.example.com/slack/callback", "redirect_uri must not include credentials"),
        ("https://app.example.com/slack/callback#token", "redirect_uri must not include a fragment"),
    ],
)
def test_slack_oauth_redirect_uri_validation_rejects_unsafe_urls(redirect_uri: str, message: str) -> None:
    with pytest.raises(SlackOAuthRedirectUriError, match=message):
        _resolve_oauth_redirect_uri(redirect_uri)


def _slack_app_settings(
    *,
    client_id_configured: bool = True,
    client_secret_configured: bool = True,
    signing_secret_configured: bool = True,
) -> SlackAppSettings:
    return SlackAppSettings(
        client_id="123.abc" if client_id_configured else None,
        client_id_configured=client_id_configured,
        client_secret_configured=client_secret_configured,
        signing_secret_configured=signing_secret_configured,
        app_token_configured=False,
        client_secret_last_four=None,
        signing_secret_last_four=None,
        app_token_last_four=None,
        last_tested_at=None,
        last_test_error=None,
    )


async def test_slack_availability_requires_app_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    service = AsyncMock()
    service.get_app_settings = AsyncMock(return_value=_slack_app_settings(client_secret_configured=False))
    service.list_installations = AsyncMock(return_value=[SimpleNamespace(slack_team_id="T123")])
    monkeypatch.setattr(
        "framework.services.slack_integration_service.get_slack_integration_service",
        lambda: service,
    )

    availability = await resolve_slack_integration_availability("tenant-a")

    assert availability.configured is False
    assert availability.integration_id == "slack_agent"
    assert availability.source == "none"
    assert availability.status == "unconfigured"
    assert availability.reason == "Slack app credentials are not configured."
    service.list_installations.assert_not_awaited()


async def test_slack_availability_uses_shared_grant_when_native_app_credentials_are_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = AsyncMock()
    service.get_app_settings = AsyncMock(return_value=_slack_app_settings(client_secret_configured=False))
    service.list_installations = AsyncMock(return_value=[])
    monkeypatch.setattr(
        "framework.services.slack_integration_service.get_slack_integration_service",
        lambda: service,
    )

    async def fake_resolve_shared_integration_grants(*_args, **_kwargs):
        return (
            SharedIntegrationGrant(
                provider_id="slack",
                scope="user",
                owner_platform="syncly",
                available=True,
                capabilities=tuple(
                    SharedIntegrationCapabilityGrant(
                        capability=capability,
                        available=True,
                        reason_code=None,
                    )
                    for capability in ("channels_read", "users_read", "message_send")
                ),
                grant_ref="syncly:integration:123",
                management_url=None,
                reason_code=None,
            ),
        )

    monkeypatch.setattr(
        "framework.services.slack_integration_service.resolve_shared_integration_grants",
        fake_resolve_shared_integration_grants,
    )

    availability = await resolve_slack_integration_availability("tenant-a")

    assert availability.configured is True
    assert availability.integration_id == "slack_agent"
    assert availability.source == "shared"
    assert availability.status == "configured"
    assert availability.reason == "Slack is available through syncly."
    service.list_installations.assert_not_awaited()


async def test_slack_dependency_availability_projects_exact_shared_capability(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = AsyncMock()
    service.get_app_settings = AsyncMock(return_value=_slack_app_settings(client_secret_configured=False))
    service.list_installations = AsyncMock(return_value=[])
    monkeypatch.setattr(
        "framework.services.slack_integration_service.get_slack_integration_service",
        lambda: service,
    )
    captured_capabilities = []

    async def fake_resolve_shared_integration_grants(requirements, **_kwargs):
        requirement = tuple(requirements)[0]
        captured_capabilities.append(requirement.capabilities)
        capability_grants = tuple(
            SharedIntegrationCapabilityGrant(
                capability=capability,
                available=capability == "message_send",
                reason_code=None if capability == "message_send" else "missing_scope",
            )
            for capability in requirement.capabilities
        )
        return (
            SharedIntegrationGrant(
                provider_id="slack",
                scope="user",
                owner_platform="syncly",
                available=False,
                capabilities=capability_grants,
                grant_ref="syncly:integration:123",
                management_url=None,
                reason_code="missing_scope",
            ),
        )

    monkeypatch.setattr(
        "framework.services.slack_integration_service.resolve_shared_integration_grants",
        fake_resolve_shared_integration_grants,
    )

    send_availability = await resolve_slack_dependency_availability(
        "tenant-a",
        ToolIntegrationDependency(provider_id="slack_agent", capability="message_send"),
    )
    search_availability = await resolve_slack_dependency_availability(
        "tenant-a",
        ToolIntegrationDependency(provider_id="slack_agent", capability="message_search"),
    )

    assert captured_capabilities == [
        (
            "channels_read",
            "users_read",
            "message_history",
            "message_search",
            "message_send",
            "reactions_write",
            "users_read_email",
            "im_write",
        )
    ]
    assert send_availability.available is True
    assert send_availability.configured is True
    assert send_availability.source == "shared"
    assert send_availability.missing_capabilities == ()

    assert search_availability.available is False
    assert search_availability.configured is False
    assert search_availability.source == "shared"
    assert search_availability.missing_capabilities == ("message_search",)
    assert search_availability.reason_code == "missing_scope"
    assert "message_search" in (search_availability.reason or "")


async def test_slack_availability_requires_enabled_installation(monkeypatch: pytest.MonkeyPatch) -> None:
    service = AsyncMock()
    service.get_app_settings = AsyncMock(return_value=_slack_app_settings())
    service.list_installations = AsyncMock(return_value=[])
    monkeypatch.setattr(
        "framework.services.slack_integration_service.get_slack_integration_service",
        lambda: service,
    )

    availability = await resolve_slack_integration_availability("tenant-a")

    assert availability.configured is False
    assert availability.source == "tenant"
    assert availability.status == "unconfigured"
    assert availability.reason == "Slack app credentials are configured, but no Slack workspace is installed."
    service.list_installations.assert_awaited_once_with(tenant_id="tenant-a", include_disabled=False)


async def test_slack_availability_configured_with_app_credentials_and_installation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = AsyncMock()
    service.get_app_settings = AsyncMock(return_value=_slack_app_settings())
    service.list_installations = AsyncMock(return_value=[SimpleNamespace(slack_team_id="T123")])
    monkeypatch.setattr(
        "framework.services.slack_integration_service.get_slack_integration_service",
        lambda: service,
    )

    availability = await resolve_slack_integration_availability("tenant-a")

    assert availability.configured is True
    assert availability.integration_id == "slack_agent"
    assert availability.source == "tenant"
    assert availability.status == "configured"
    assert availability.reason is None


class _ScalarResult:
    def __init__(self, row):
        self._row = row

    def scalar_one_or_none(self):
        return self._row

    def all(self):
        return list(self._row)


class _LookupSession:
    def __init__(self, row):
        self._row = row
        self.statements = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, _exc_type, _exc, _traceback):
        return False

    async def execute(self, statement):
        self.statements.append(statement)
        return _ScalarResult(self._row)


class _SaveSession(_LookupSession):
    def add(self, row):
        self._row = row

    async def commit(self):
        return None


class _MetadataUpdateSession(_SaveSession):
    def __init__(self, row):
        super().__init__(row)
        self.refreshed = []

    async def refresh(self, row):
        self.refreshed.append(row)


class _LookupDatabase:
    def __init__(self, session):
        self._session = session

    def async_session_factory(self):
        return self._session


class _SlackAuthTestResponse:
    def __init__(self, payload):
        self._payload = payload

    def raise_for_status(self):
        return None

    def json(self):
        return self._payload


class _SlackAuthTestClient:
    payload = {}
    requests = []

    def __init__(self, *, timeout):
        self.timeout = timeout

    async def __aenter__(self):
        return self

    async def __aexit__(self, _exc_type, _exc, _traceback):
        return False

    async def post(self, url, *, headers):
        self.requests.append({"headers": headers, "timeout": self.timeout, "url": url})
        return _SlackAuthTestResponse(self.payload)


@pytest.mark.asyncio
async def test_tenant_slack_app_settings_store_credentials_encrypted(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ENCRYPTION_KEY", "0" * 64)
    get_encryption_service.cache_clear()
    try:
        session = _SaveSession(None)
        service = SlackIntegrationService()

        @contextlib.asynccontextmanager
        async def fake_database_for_tenant(tenant_id: str):
            assert tenant_id == "tenant-a"
            yield _LookupDatabase(session)

        service._database_for_tenant = fake_database_for_tenant  # type: ignore[method-assign]

        settings = await service.save_app_settings(
            tenant_id="tenant-a",
            updated_by_user_id="auth0|admin",
            client_id="123.abc",
            client_secret="client-secret",
            signing_secret="signing-secret",
        )

        stored = session._row
        assert stored.integration_id == "slack_agent"
        assert stored.status == "configured"
        assert stored.encrypted_credentials["client_secret"] != "client-secret"
        assert "client-secret" not in stored.encrypted_credentials["client_secret"]
        assert settings.client_id == "123.abc"
        assert settings.client_secret_configured is True
        assert settings.signing_secret_configured is True
        assert settings.client_secret_last_four == "cret"
    finally:
        get_encryption_service.cache_clear()


@pytest.mark.asyncio
async def test_get_installation_lookup_returns_workspace_row() -> None:
    row = SimpleNamespace(
        slack_team_id="T123",
        is_enabled=True,
        encrypted_bot_token="ciphertext",
        updated_at=datetime(2026, 1, 1),
    )
    session = _LookupSession(row)
    service = SlackIntegrationService()

    @contextlib.asynccontextmanager
    async def fake_database_for_tenant(tenant_id: str):
        assert tenant_id == "tenant-a"
        yield _LookupDatabase(session)

    service._database_for_tenant = fake_database_for_tenant  # type: ignore[method-assign]

    found = await service.get_installation(tenant_id="tenant-a", slack_team_id="T123")

    assert found is row
    assert len(session.statements) == 1


@pytest.mark.asyncio
async def test_enabled_installation_tokens_batch_unique_teams_in_one_query() -> None:
    rows = [
        SimpleNamespace(
            slack_team_id="T456",
            is_enabled=True,
            encrypted_bot_token="cipher-bot-b",
            encrypted_user_token=None,
        ),
        SimpleNamespace(
            slack_team_id="T123",
            is_enabled=True,
            encrypted_bot_token="cipher-bot-a",
            encrypted_user_token="cipher-user-a",
        ),
    ]
    session = _LookupSession(rows)
    service = SlackIntegrationService()
    service._encryption = SimpleNamespace(
        decrypt=lambda value: {
            "cipher-bot-a": "xoxb-team-a",
            "cipher-user-a": "xoxp-team-a",
            "cipher-bot-b": "xoxb-team-b",
        }[value]
    )

    @contextlib.asynccontextmanager
    async def fake_database_for_tenant(tenant_id: str):
        assert tenant_id == "tenant-a"
        yield _LookupDatabase(session)

    service._database_for_tenant = fake_database_for_tenant  # type: ignore[method-assign]

    tokens_by_team = await service.get_enabled_installation_tokens_by_team(
        tenant_id="tenant-a",
        slack_team_ids=["T456", "T123", "T456", "T123"],
    )

    assert tokens_by_team == {
        "T123": SlackInstallationTokens(bot_token="xoxb-team-a", user_token="xoxp-team-a"),
        "T456": SlackInstallationTokens(bot_token="xoxb-team-b"),
    }
    assert len(session.statements) == 1
    compiled = str(session.statements[0].compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}))
    assert "slack_installations.slack_team_id IN ('T123', 'T456')" in compiled
    assert "slack_installations.is_enabled" in compiled
    assert "slack_installations.slack_team_name" not in compiled


@pytest.mark.asyncio
async def test_enabled_installation_tokens_batch_preserves_missing_and_disabled_errors() -> None:
    session = _LookupSession(
        [
            SimpleNamespace(
                slack_team_id="T123",
                is_enabled=True,
                encrypted_bot_token="cipher-bot-a",
                encrypted_user_token=None,
            ),
            SimpleNamespace(
                slack_team_id="T456",
                is_enabled=False,
                encrypted_bot_token="cipher-bot-b",
                encrypted_user_token=None,
            ),
        ]
    )
    service = SlackIntegrationService()

    @contextlib.asynccontextmanager
    async def fake_database_for_tenant(tenant_id: str):
        assert tenant_id == "tenant-a"
        yield _LookupDatabase(session)

    service._database_for_tenant = fake_database_for_tenant  # type: ignore[method-assign]

    with pytest.raises(SlackInstallationDisabledError, match="'T456'.*disabled"):
        await service.get_enabled_installation_tokens_by_team(
            tenant_id="tenant-a",
            slack_team_ids=["T123", "T456"],
        )

    with pytest.raises(SlackInstallationNotFoundError, match="'T789'.*not installed"):
        await service.get_enabled_installation_tokens_by_team(
            tenant_id="tenant-a",
            slack_team_ids=["T123", "T789"],
        )

    assert len(session.statements) == 2


@pytest.mark.asyncio
async def test_enabled_installation_tokens_batch_fails_atomically_on_decryption_error() -> None:
    session = _LookupSession(
        [
            SimpleNamespace(
                slack_team_id="T123",
                is_enabled=True,
                encrypted_bot_token="cipher-bot-a",
                encrypted_user_token=None,
            ),
            SimpleNamespace(
                slack_team_id="T456",
                is_enabled=True,
                encrypted_bot_token="invalid-ciphertext",
                encrypted_user_token=None,
            ),
        ]
    )
    service = SlackIntegrationService()

    def decrypt(value: str) -> str:
        if value == "invalid-ciphertext":
            raise ValueError("invalid ciphertext")
        return "xoxb-team-a"

    service._encryption = SimpleNamespace(decrypt=decrypt)

    @contextlib.asynccontextmanager
    async def fake_database_for_tenant(tenant_id: str):
        assert tenant_id == "tenant-a"
        yield _LookupDatabase(session)

    service._database_for_tenant = fake_database_for_tenant  # type: ignore[method-assign]

    with pytest.raises(RuntimeError, match="Slack bot token could not be decrypted"):
        await service.get_enabled_installation_tokens_by_team(
            tenant_id="tenant-a",
            slack_team_ids=["T123", "T456"],
        )

    assert len(session.statements) == 1


@pytest.mark.asyncio
async def test_update_thread_binding_metadata_locks_binding_row_before_merge() -> None:
    row = SimpleNamespace(extra_metadata={"route": "message.im"}, last_slack_message_ts="171.1")
    session = _MetadataUpdateSession(row)
    service = SlackIntegrationService()

    @contextlib.asynccontextmanager
    async def fake_database_for_tenant(tenant_id: str):
        assert tenant_id == "tenant-a"
        yield _LookupDatabase(session)

    service._database_for_tenant = fake_database_for_tenant  # type: ignore[method-assign]

    updated = await service.update_thread_binding_metadata(
        tenant_id="tenant-a",
        slack_team_id="T123",
        slack_channel_id="D123",
        slack_thread_ts="171.1",
        extra_metadata={"assistant_context": {"channel_id": "C999"}},
        last_slack_message_ts="171.2",
    )

    assert updated is row
    assert row.extra_metadata == {
        "route": "message.im",
        "assistant_context": {"channel_id": "C999"},
    }
    assert row.last_slack_message_ts == "171.2"
    assert session.refreshed == [row]
    compiled = str(session.statements[0].compile(dialect=postgresql.dialect()))
    assert " FOR UPDATE" in compiled


@pytest.mark.asyncio
async def test_require_enabled_installation_blocks_disabled_install() -> None:
    service = SlackIntegrationService()
    service.get_installation = AsyncMock(return_value=SimpleNamespace(slack_team_id="T123", is_enabled=False))

    with pytest.raises(SlackInstallationDisabledError, match="disabled"):
        await service.require_enabled_installation(tenant_id="tenant-a", slack_team_id="T123")


@pytest.mark.asyncio
async def test_slack_thread_origin_type_is_valid_for_conversations() -> None:
    assert SLACK_THREAD_ORIGIN_TYPE == "slack_thread"
    assert SLACK_THREAD_ORIGIN_TYPE in CONVERSATION_ORIGIN_TYPES
    assert slack_thread_origin_id(slack_team_id="T123", slack_channel_id="C123", slack_thread_ts="171.123") == (
        "slack:T123:C123:171.123"
    )

    db = AsyncMock()
    db.create_conversation.side_effect = lambda conversation: conversation

    with patch("framework.services.conversation_service.get_database", new=AsyncMock(return_value=db)):
        conversation = await ConversationService.create_conversation(
            owner_user_id="auth0|alice",
            agent_id="67029aec-da5c-4895-8855-0bb6a725c503",
            origin_type=SLACK_THREAD_ORIGIN_TYPE,
            origin_id="slack:T123:C123:171.123",
        )

    assert conversation.origin_type == SLACK_THREAD_ORIGIN_TYPE
    assert conversation.origin_id == "slack:T123:C123:171.123"


@pytest.mark.asyncio
async def test_slack_database_for_tenant_rejects_blank_tenant() -> None:
    service = SlackIntegrationService()

    with pytest.raises(ValueError, match="tenant_id is required"):
        async with service._database_for_tenant(" "):
            raise AssertionError("Blank tenant should fail before database lookup.")


@pytest.mark.asyncio
async def test_slack_optional_team_filters_reject_blank_values() -> None:
    service = SlackIntegrationService()

    with pytest.raises(ValueError, match="slack_team_id is required"):
        await service.list_user_links(tenant_id="tenant-a", slack_team_id=" ")

    with pytest.raises(ValueError, match="slack_team_id is required"):
        await service.get_latest_event_receipt(tenant_id="tenant-a", slack_team_id=" ")


@pytest.mark.asyncio
async def test_slack_user_email_matching_is_case_and_whitespace_insensitive() -> None:
    assert slack_user_emails_match(" Alice@Example.com ", "alice@example.com")
    assert not slack_user_emails_match("alice@example.com", "bob@example.com")
    assert not slack_user_emails_match(None, "alice@example.com")

    service = SlackIntegrationService()
    service.upsert_user_link = AsyncMock()

    with pytest.raises(SlackUserEmailMismatchError):
        await service.link_user_from_matching_email(
            tenant_id="tenant-a",
            slack_team_id="T123",
            slack_user_id="U123",
            slack_email="alice@example.com",
            principal_id="not-a-canonical-principal",
            auth0_email="bob@example.com",
        )

    service.upsert_user_link.assert_not_called()


@pytest.mark.asyncio
async def test_slack_installation_connection_records_success(monkeypatch: pytest.MonkeyPatch) -> None:
    _SlackAuthTestClient.payload = {
        "ok": True,
        "team": "Acme",
        "team_id": "T123",
        "user_id": "U123",
        "bot_id": "B123",
    }
    _SlackAuthTestClient.requests = []
    monkeypatch.setattr("framework.services.slack_integration_service.httpx.AsyncClient", _SlackAuthTestClient)

    recorded_results = []
    service = SlackIntegrationService()
    service.get_installation_tokens = AsyncMock(return_value=SlackInstallationTokens(bot_token="xoxb-secret"))

    async def record_app_test_result(**kwargs):
        recorded_results.append(kwargs)

    service.record_app_test_result = record_app_test_result  # type: ignore[method-assign]

    result = await service.test_installation_connection(tenant_id="tenant-a", slack_team_id="T123")

    assert result.ok is True
    assert result.team == "Acme"
    assert result.team_id == "T123"
    assert recorded_results == [
        {
            "tenant_id": "tenant-a",
            "tested_at": result.tested_at,
            "error": None,
        }
    ]
    assert _SlackAuthTestClient.requests == [
        {
            "headers": {"Authorization": "Bearer xoxb-secret"},
            "timeout": 15,
            "url": "https://slack.com/api/auth.test",
        }
    ]


@pytest.mark.asyncio
async def test_slack_installation_connection_records_slack_api_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    _SlackAuthTestClient.payload = {"ok": False, "error": "invalid_auth"}
    _SlackAuthTestClient.requests = []
    monkeypatch.setattr("framework.services.slack_integration_service.httpx.AsyncClient", _SlackAuthTestClient)

    recorded_results = []
    service = SlackIntegrationService()
    service.get_installation_tokens = AsyncMock(return_value=SlackInstallationTokens(bot_token="xoxb-secret"))

    async def record_app_test_result(**kwargs):
        recorded_results.append(kwargs)

    service.record_app_test_result = record_app_test_result  # type: ignore[method-assign]

    result = await service.test_installation_connection(tenant_id="tenant-a", slack_team_id="T123")

    assert result.ok is False
    assert result.error == "invalid_auth"
    assert recorded_results == [
        {
            "tenant_id": "tenant-a",
            "tested_at": result.tested_at,
            "error": "invalid_auth",
        }
    ]
