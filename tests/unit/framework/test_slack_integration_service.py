from __future__ import annotations

import contextlib
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from framework.database.base import CONVERSATION_ORIGIN_TYPES, SLACK_THREAD_ORIGIN_TYPE
from framework.services.conversation_service import ConversationService
from framework.services.slack_integration_service import (
    SlackInstallationDisabledError,
    SlackIntegrationService,
    SlackUserEmailMismatchError,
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


class _LookupDatabase:
    def __init__(self, session):
        self._session = session

    def async_session_factory(self):
        return self._session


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
