from __future__ import annotations

import contextlib
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy.dialects import postgresql

from framework.database.base import CONVERSATION_ORIGIN_TYPES, SLACK_THREAD_ORIGIN_TYPE
from framework.services.conversation_service import ConversationService
from framework.services.slack_integration_service import (
    SlackInstallationDisabledError,
    SlackInstallationTokens,
    SlackIntegrationService,
    SlackOAuthRedirectUriError,
    SlackUserEmailMismatchError,
    _resolve_oauth_redirect_uri,
    slack_thread_origin_id,
    slack_user_emails_match,
)
from framework.utils.encryption import get_encryption_service

pytestmark = [pytest.mark.unit, pytest.mark.fast]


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


class _ScalarResult:
    def __init__(self, row):
        self._row = row

    def scalar_one_or_none(self):
        return self._row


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
            auth0_user_id="auth0|bob",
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
