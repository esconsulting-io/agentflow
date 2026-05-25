from types import SimpleNamespace
from typing import Any
from uuid import uuid4

from fastapi import HTTPException
import pytest

from app.endpoints import slack_admin

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def _admin_user() -> Any:
    return SimpleNamespace(tenant_name="tenant-a", auth0_user_id="auth0|admin")


def _installation() -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid4(),
        slack_team_id="T123",
        slack_team_name="Example",
        slack_enterprise_id=None,
        slack_enterprise_name=None,
        app_id="A123",
        bot_user_id="B123",
        installed_by_slack_user_id="U123",
        installed_by_user_id="auth0|admin",
        bot_scopes=["chat:write"],
        user_scopes=[],
        bot_token_fingerprint=None,
        bot_token_last_four="oken",
        user_token_fingerprint=None,
        user_token_last_four=None,
        encrypted_bot_token="ciphertext",
        encrypted_user_token=None,
        is_enabled=True,
    )


@pytest.mark.asyncio
async def test_oauth_install_url_persists_server_state(monkeypatch: pytest.MonkeyPatch) -> None:
    class FakeSlackService:
        async def create_oauth_state(self, *, tenant_id, admin_user_id, redirect_uri):
            assert tenant_id == "tenant-a"
            assert admin_user_id == "auth0|admin"
            assert redirect_uri == "https://app.example.com/slack/callback"
            return "slack_state"

        def build_oauth_authorize_url(self, *, state, redirect_uri):
            assert state == "slack_state"
            assert redirect_uri == "https://app.example.com/slack/callback"
            return "https://slack.com/oauth/v2/authorize?state=slack_state"

    monkeypatch.setattr(slack_admin, "get_slack_integration_service", lambda: FakeSlackService())

    result = await slack_admin.get_slack_oauth_install_url(
        redirect_uri="https://app.example.com/slack/callback",
        current_user=_admin_user(),
    )

    assert result.state == "slack_state"
    assert "state=slack_state" in result.install_url


@pytest.mark.asyncio
async def test_oauth_exchange_consumes_state_before_installing(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []

    class FakeSlackService:
        async def consume_oauth_state(self, *, tenant_id, admin_user_id, state, redirect_uri):
            assert tenant_id == "tenant-a"
            assert admin_user_id == "auth0|admin"
            assert state == "slack_state"
            assert redirect_uri == "https://app.example.com/slack/callback"
            calls.append("consume")

        async def exchange_oauth_code(self, *, tenant_id, code, redirect_uri, installed_by_user_id):
            assert tenant_id == "tenant-a"
            assert code == "oauth_code"
            assert redirect_uri == "https://app.example.com/slack/callback"
            assert installed_by_user_id == "auth0|admin"
            calls.append("exchange")
            return _installation()

    monkeypatch.setattr(slack_admin, "get_slack_integration_service", lambda: FakeSlackService())

    result = await slack_admin.exchange_slack_oauth_code(
        slack_admin.SlackOAuthExchangeRequest(
            code="oauth_code",
            state="slack_state",
            redirect_uri="https://app.example.com/slack/callback",
        ),
        current_user=_admin_user(),
    )

    assert calls == ["consume", "exchange"]
    assert result.slack_team_id == "T123"


@pytest.mark.asyncio
async def test_oauth_exchange_rejects_invalid_state(monkeypatch: pytest.MonkeyPatch) -> None:
    class FakeSlackService:
        async def consume_oauth_state(self, **_kwargs):
            raise ValueError("Invalid or expired Slack OAuth state.")

        async def exchange_oauth_code(self, **_kwargs):
            raise AssertionError("OAuth code exchange should not run when state validation fails")

    monkeypatch.setattr(slack_admin, "get_slack_integration_service", lambda: FakeSlackService())

    with pytest.raises(HTTPException) as exc_info:
        await slack_admin.exchange_slack_oauth_code(
            slack_admin.SlackOAuthExchangeRequest(code="oauth_code", state="bad_state"),
            current_user=_admin_user(),
        )

    assert exc_info.value.status_code == 400
