from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

from fastapi import HTTPException
import pytest

from app.endpoints import slack_admin

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def _admin_user() -> Any:
    return SimpleNamespace(
        tenant_name="tenant-a",
        user_id="auth0|admin",
        email="admin@example.com",
        name="Admin User",
    )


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
        updated_at=datetime(2026, 1, 2, tzinfo=timezone.utc),
    )


class _FakeRequest:
    def url_for(self, route_name: str, **path_params: str):
        from starlette.datastructures import URL

        tenant_id = path_params["tenant_id"]
        if route_name == "receive_tenant_slack_event":
            return URL(f"https://agentflow.example/api/v1/slack/tenants/{tenant_id}/events")
        if route_name == "receive_tenant_slack_interactivity":
            return URL(f"https://agentflow.example/api/v1/slack/tenants/{tenant_id}/interactivity")
        if route_name == "receive_tenant_slack_command":
            return URL(f"https://agentflow.example/api/v1/slack/tenants/{tenant_id}/commands")
        raise AssertionError(f"Unexpected route name: {route_name}")


def _app_settings(*, app_token_configured: bool = False) -> SimpleNamespace:
    return SimpleNamespace(
        client_id="123.abc",
        client_id_configured=True,
        client_secret_configured=True,
        signing_secret_configured=True,
        app_token_configured=app_token_configured,
        client_secret_last_four="cret",
        signing_secret_last_four="ning",
        app_token_last_four="xapp" if app_token_configured else None,
        last_tested_at=datetime(2026, 1, 3, tzinfo=timezone.utc),
        last_test_error=None,
    )


@pytest.mark.asyncio
async def test_slack_settings_returns_tenant_app_status_and_callback_urls(monkeypatch: pytest.MonkeyPatch) -> None:
    class FakeSlackService:
        async def require_bot(self, *, tenant_id):
            return SimpleNamespace(agent_id="agent-selected", bot_scopes=["commands", "chat:write"], is_active=True)

        async def get_app_settings(self, *, tenant_id):
            assert tenant_id == "tenant-a"
            return _app_settings()

    monkeypatch.setattr(slack_admin, "get_slack_integration_service", lambda _bot_id=None: FakeSlackService())

    result = await slack_admin.get_slack_settings(request=_FakeRequest(), current_user=_admin_user())

    assert result.client_id == "123.abc"
    assert result.client_secret_last_four == "cret"
    assert (
        result.event_request_url
        == f"https://agentflow.example/api/v1/slack/tenants/tenant-a/events?bot_id={slack_admin.DEFAULT_SLACK_BOT_ID}"
    )
    assert (
        result.interactivity_request_url
        == f"https://agentflow.example/api/v1/slack/tenants/tenant-a/interactivity?bot_id={slack_admin.DEFAULT_SLACK_BOT_ID}"
    )


@pytest.mark.asyncio
async def test_save_slack_settings_updates_tenant_app_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[dict] = []

    class FakeSlackService:
        async def require_bot(self, *, tenant_id):
            return SimpleNamespace(agent_id="agent-selected", bot_scopes=["commands", "chat:write"], is_active=True)

        async def save_app_settings(self, **kwargs):
            calls.append(kwargs)
            return _app_settings()

    monkeypatch.setattr(slack_admin, "get_slack_integration_service", lambda _bot_id=None: FakeSlackService())

    result = await slack_admin.save_slack_settings(
        request_body=slack_admin.SlackAppSettingsRequest(
            client_id="123.abc",
            client_secret="client-secret",
            signing_secret="signing-secret",
        ),
        request=_FakeRequest(),
        current_user=_admin_user(),
    )

    assert result.client_id_configured is True
    assert calls == [
        {
            "tenant_id": "tenant-a",
            "updated_by_user_id": "auth0|admin",
            "client_id": "123.abc",
            "client_secret": "client-secret",
            "signing_secret": "signing-secret",
        }
    ]


@pytest.mark.asyncio
async def test_slack_health_includes_install_event_and_test_readiness(monkeypatch: pytest.MonkeyPatch) -> None:
    latest_event = SimpleNamespace(
        received_at=datetime(2026, 1, 4, tzinfo=timezone.utc),
        processing_status="processed",
        error_info=None,
    )

    class FakeSlackService:
        async def require_bot(self, *, tenant_id):
            return SimpleNamespace(agent_id="agent-selected", bot_scopes=["commands", "chat:write"], is_active=True)

        async def list_installations(self, *, tenant_id, include_disabled):
            assert tenant_id == "tenant-a"
            assert include_disabled is True
            return [_installation()]

        async def get_app_settings(self, *, tenant_id):
            assert tenant_id == "tenant-a"
            return _app_settings()

        async def get_latest_event_receipt(self, *, tenant_id, processing_status=None):
            assert tenant_id == "tenant-a"
            assert processing_status is None
            return latest_event

        async def list_user_links(self, *, tenant_id, slack_team_id=None):
            assert tenant_id == "tenant-a"
            assert slack_team_id is None
            return [SimpleNamespace(is_active=True)]

    monkeypatch.setattr(slack_admin, "get_slack_integration_service", lambda _bot_id=None: FakeSlackService())

    result = await slack_admin.get_slack_health(current_user=_admin_user())

    assert result.status == "ok"
    assert result.installations_enabled == 1
    assert result.last_installation_at == datetime(2026, 1, 2, tzinfo=timezone.utc)
    assert result.last_event_at == datetime(2026, 1, 4, tzinfo=timezone.utc)
    assert result.last_event_status == "processed"
    assert result.last_event_error is None
    assert result.last_tested_at == datetime(2026, 1, 3, tzinfo=timezone.utc)
    assert result.last_test_error is None


@pytest.mark.asyncio
async def test_slack_health_reports_socket_mode_from_tenant_app_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class FakeSlackService:
        async def require_bot(self, *, tenant_id):
            return SimpleNamespace(agent_id="agent-selected", bot_scopes=["commands", "chat:write"], is_active=True)

        async def list_installations(self, *, tenant_id, include_disabled):
            return [_installation()]

        async def get_app_settings(self, *, tenant_id):
            return _app_settings(app_token_configured=True)

        async def get_latest_event_receipt(self, *, tenant_id, processing_status=None):
            return None

        async def list_user_links(self, *, tenant_id, slack_team_id=None):
            return [SimpleNamespace(is_active=True)]

    monkeypatch.setattr(slack_admin, "get_slack_integration_service", lambda _bot_id=None: FakeSlackService())
    result = await slack_admin.get_slack_health(current_user=_admin_user())

    assert result.socket_mode_enabled is True
    assert result.app_token_configured is True
    assert result.status == "ok"


@pytest.mark.asyncio
async def test_slack_health_includes_latest_event_error_when_latest_event_failed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    latest_event = SimpleNamespace(
        received_at=datetime(2026, 1, 4, tzinfo=timezone.utc),
        processing_status="failed",
        error_info={"message": "Delivery failed"},
    )

    class FakeSlackService:
        async def require_bot(self, *, tenant_id):
            return SimpleNamespace(agent_id="agent-selected", bot_scopes=["commands", "chat:write"], is_active=True)

        async def list_installations(self, *, tenant_id, include_disabled):
            assert tenant_id == "tenant-a"
            assert include_disabled is True
            return [_installation()]

        async def get_app_settings(self, *, tenant_id):
            assert tenant_id == "tenant-a"
            return _app_settings()

        async def get_latest_event_receipt(self, *, tenant_id, processing_status=None):
            assert tenant_id == "tenant-a"
            assert processing_status is None
            return latest_event

        async def list_user_links(self, *, tenant_id, slack_team_id=None):
            assert tenant_id == "tenant-a"
            assert slack_team_id is None
            return []

    monkeypatch.setattr(slack_admin, "get_slack_integration_service", lambda _bot_id=None: FakeSlackService())

    result = await slack_admin.get_slack_health(current_user=_admin_user())

    assert result.status == "misconfigured"
    assert result.last_event_status == "failed"
    assert result.last_event_error == "Delivery failed"


@pytest.mark.asyncio
async def test_slack_installation_test_returns_connection_result(monkeypatch: pytest.MonkeyPatch) -> None:
    tested_at = datetime(2026, 1, 5, tzinfo=timezone.utc)

    class FakeSlackService:
        async def require_bot(self, *, tenant_id):
            return SimpleNamespace(agent_id="agent-selected", bot_scopes=["commands", "chat:write"], is_active=True)

        async def test_installation_connection(self, *, tenant_id, slack_team_id):
            assert tenant_id == "tenant-a"
            assert slack_team_id == "T123"
            return SimpleNamespace(
                slack_team_id="T123",
                ok=True,
                tested_at=tested_at,
                team="Example",
                team_id="T123",
                user_id="U123",
                bot_id="B123",
                error=None,
            )

    monkeypatch.setattr(slack_admin, "get_slack_integration_service", lambda _bot_id=None: FakeSlackService())

    result = await slack_admin.test_slack_installation("T123", current_user=_admin_user())

    assert result.ok is True
    assert result.tested_at == tested_at
    assert result.team == "Example"


@pytest.mark.asyncio
async def test_oauth_install_url_persists_server_state(monkeypatch: pytest.MonkeyPatch) -> None:
    class FakeSlackService:
        async def require_bot(self, *, tenant_id):
            return SimpleNamespace(agent_id="agent-selected", bot_scopes=["commands", "chat:write"], is_active=True)

        async def create_oauth_state(self, *, tenant_id, admin_user_id, redirect_uri):
            assert tenant_id == "tenant-a"
            assert admin_user_id == "auth0|admin"
            assert redirect_uri == "https://app.example.com/slack/callback"
            return "slack_state"

        async def build_oauth_authorize_url(self, *, tenant_id, state, redirect_uri):
            assert tenant_id == "tenant-a"
            assert state == "slack_state"
            assert redirect_uri == "https://app.example.com/slack/callback"
            return "https://slack.com/oauth/v2/authorize?state=slack_state"

    monkeypatch.setattr(slack_admin, "get_slack_integration_service", lambda _bot_id=None: FakeSlackService())

    result = await slack_admin.get_slack_oauth_install_url(
        redirect_uri="https://app.example.com/slack/callback",
        current_user=_admin_user(),
    )

    assert result.state == "slack_state"
    assert "state=slack_state" in result.install_url


@pytest.mark.asyncio
async def test_oauth_install_url_rejects_invalid_redirect_uri(monkeypatch: pytest.MonkeyPatch) -> None:
    class FakeSlackService:
        async def require_bot(self, *, tenant_id):
            return SimpleNamespace(agent_id="agent-selected", bot_scopes=["commands", "chat:write"], is_active=True)

        async def create_oauth_state(self, **_kwargs):
            raise slack_admin.SlackOAuthRedirectUriError("redirect_uri must use http or https")

        async def build_oauth_authorize_url(self, **_kwargs):
            raise AssertionError("Slack authorize URL should not be built for invalid redirect_uri")

    monkeypatch.setattr(slack_admin, "get_slack_integration_service", lambda _bot_id=None: FakeSlackService())

    with pytest.raises(HTTPException) as exc_info:
        await slack_admin.get_slack_oauth_install_url(
            redirect_uri="javascript:alert(1)",
            current_user=_admin_user(),
        )

    assert exc_info.value.status_code == 400
    assert exc_info.value.detail == "redirect_uri must use http or https"


@pytest.mark.asyncio
async def test_oauth_exchange_consumes_state_before_installing_and_links_admin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []

    class FakeSlackService:
        async def require_bot(self, *, tenant_id):
            return SimpleNamespace(agent_id="agent-selected", bot_scopes=["commands", "chat:write"], is_active=True)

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

        async def link_installing_admin(
            self,
            *,
            tenant_id,
            slack_team_id,
            slack_user_id,
            user_id,
            auth0_email,
            display_name,
        ):
            assert tenant_id == "tenant-a"
            assert slack_team_id == "T123"
            assert slack_user_id == "U123"
            assert user_id == "auth0|admin"
            assert auth0_email == "admin@example.com"
            assert display_name == "Admin User"
            calls.append("link")

    monkeypatch.setattr(slack_admin, "get_slack_integration_service", lambda _bot_id=None: FakeSlackService())

    result = await slack_admin.exchange_slack_oauth_code(
        slack_admin.SlackOAuthExchangeRequest(
            code="oauth_code",
            state="slack_state",
            redirect_uri="https://app.example.com/slack/callback",
        ),
        current_user=_admin_user(),
    )

    assert calls == ["consume", "exchange", "link"]
    assert result.slack_team_id == "T123"


@pytest.mark.asyncio
async def test_oauth_exchange_rejects_invalid_state(monkeypatch: pytest.MonkeyPatch) -> None:
    class FakeSlackService:
        async def require_bot(self, *, tenant_id):
            return SimpleNamespace(agent_id="agent-selected", bot_scopes=["commands", "chat:write"], is_active=True)

        async def consume_oauth_state(self, **_kwargs):
            raise ValueError("Invalid or expired Slack OAuth state.")

        async def exchange_oauth_code(self, **_kwargs):
            raise AssertionError("OAuth code exchange should not run when state consumption fails")

    monkeypatch.setattr(slack_admin, "get_slack_integration_service", lambda _bot_id=None: FakeSlackService())

    with pytest.raises(HTTPException) as exc_info:
        await slack_admin.exchange_slack_oauth_code(
            slack_admin.SlackOAuthExchangeRequest(code="oauth_code", state="bad_state"),
            current_user=_admin_user(),
        )

    assert exc_info.value.status_code == 400
