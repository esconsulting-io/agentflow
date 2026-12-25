from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
import pytest

from agentflow_core.app.endpoints import slack_admin
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.utils.principal_ref import PrincipalRef
from tests.fixtures.principals import canonical_test_user_id

_ADMIN_SUBJECT = "auth0|admin"
_ADMIN_IDENTITY = PrincipalRef(
    provider="auth0", issuer="https://tenant.auth0.test", subject=_ADMIN_SUBJECT, kind="human"
)
_ADMIN_ID = _ADMIN_IDENTITY.user_id


@pytest.fixture(autouse=True)
def configured_slack_identity_provider(monkeypatch):
    monkeypatch.setattr(slack_admin.settings, "AUTH0_ISSUER", _ADMIN_IDENTITY.issuer)


def _api_client(principal: AuthenticatedPrincipal) -> TestClient:
    app = FastAPI()
    from agentflow_core.app.api_errors import ApiError, api_error_handler
    from agentflow_core.app.endpoints.slack_events import router as slack_events_router

    app.add_exception_handler(ApiError, api_error_handler)
    app.include_router(slack_admin.router, prefix="/api/v1")
    app.include_router(slack_events_router, prefix="/api/v1")
    app.dependency_overrides[slack_admin.get_current_principal] = lambda: principal
    return TestClient(app)


_SLACK_ADMIN_DENIED = "Tenant admin permission required for Slack integration settings."


def _denied_body(response) -> tuple[str, str]:
    """Policy refusals are coded ``ApiError`` bodies; ``detail`` is the deprecated mirror of the message."""
    body = response.json()
    assert body["detail"] == body["message"]
    return body["code"], body["message"]


def _admin_user() -> AuthenticatedPrincipal:
    return AuthenticatedPrincipal(
        identity=_ADMIN_IDENTITY,
        tenant_name="tenant-a",
        email="admin@example.com",
        name="Admin User",
        token_scopes=("agentflow:admin",),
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
        installed_by_user_id=_ADMIN_ID,
        bot_scopes=["chat:write"],
        user_scopes=[],
        bot_token_fingerprint=None,
        bot_token_last_four="oken",
        user_token_fingerprint=None,
        user_token_last_four=None,
        encrypted_bot_token="ciphertext",
        encrypted_user_token=None,
        archived_at=None,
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


def _app_settings(
    *, app_token_configured: bool = False, provisioning: slack_admin.SlackProvisioningStatus | None = None
) -> SimpleNamespace:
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
        agent_id="agent-selected",
        bot_scopes=("commands", "chat:write"),
        is_active=True,
        provisioning=provisioning,
    )


@pytest.mark.parametrize("stage", [None, "created"])
async def test_slack_settings_returns_tenant_app_status_and_callback_urls(
    monkeypatch: pytest.MonkeyPatch, stage
) -> None:
    provisioning = (
        slack_admin.SlackProvisioningStatus(stage=stage, app_id="A123", bot_username="assistant") if stage else None
    )

    class FakeSlackService:
        async def get_app_settings(self, *, tenant_id):
            assert tenant_id == "tenant-a"
            return _app_settings(provisioning=provisioning)

    monkeypatch.setattr(slack_admin, "get_slack_integration_service", lambda _bot_id=None: FakeSlackService())

    result = await slack_admin.get_slack_settings(request=_FakeRequest(), current_user=_admin_user())

    assert result.provisioning == provisioning
    assert result.default_agent_ref == "agent-selected"
    assert result.bot_scopes == "commands,chat:write"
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


async def test_save_slack_settings_updates_tenant_app_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[dict] = []

    class FakeSlackService:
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
            "updated_by_user_id": _ADMIN_ID,
            "client_id": "123.abc",
            "client_secret": "client-secret",
            "signing_secret": "signing-secret",
        }
    ]


async def test_slack_health_includes_install_event_and_test_readiness(monkeypatch: pytest.MonkeyPatch) -> None:
    latest_event = SimpleNamespace(
        received_at=datetime(2026, 1, 4, tzinfo=timezone.utc),
        processing_status="processed",
        error_info=None,
    )

    class FakeSlackService:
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


async def test_slack_health_reports_socket_mode_from_tenant_app_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class FakeSlackService:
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


async def test_slack_health_includes_latest_event_error_when_latest_event_failed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    latest_event = SimpleNamespace(
        received_at=datetime(2026, 1, 4, tzinfo=timezone.utc),
        processing_status="failed",
        error_info={"message": "Delivery failed"},
    )

    class FakeSlackService:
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


async def test_slack_installation_test_returns_connection_result(monkeypatch: pytest.MonkeyPatch) -> None:
    tested_at = datetime(2026, 1, 5, tzinfo=timezone.utc)

    class FakeSlackService:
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


async def test_oauth_install_url_persists_server_state(monkeypatch: pytest.MonkeyPatch) -> None:
    class FakeSlackService:
        async def create_oauth_state(self, *, tenant_id, admin_user_id, redirect_uri):
            assert tenant_id == "tenant-a"
            assert admin_user_id == _ADMIN_ID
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


async def test_oauth_install_url_rejects_invalid_redirect_uri(monkeypatch: pytest.MonkeyPatch) -> None:
    class FakeSlackService:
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


async def test_oauth_exchange_consumes_state_and_keeps_user_linking_separate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []

    class FakeSlackService:
        async def consume_oauth_state(self, *, tenant_id, admin_user_id, state, redirect_uri):
            assert tenant_id == "tenant-a"
            assert admin_user_id == _ADMIN_ID
            assert state == "slack_state"
            assert redirect_uri == "https://app.example.com/slack/callback"
            calls.append("consume")

        async def exchange_oauth_code(self, *, tenant_id, code, redirect_uri, installed_by_user_id):
            assert tenant_id == "tenant-a"
            assert code == "oauth_code"
            assert redirect_uri == "https://app.example.com/slack/callback"
            assert installed_by_user_id == _ADMIN_ID
            calls.append("exchange")
            return _installation()

        async def link_installing_admin(
            self,
            *,
            tenant_id,
            slack_team_id,
            slack_user_id,
            principal_id,
            auth0_email,
            display_name,
        ):
            assert tenant_id == "tenant-a"
            assert slack_team_id == "T123"
            assert slack_user_id == "U123"
            assert principal_id == _ADMIN_ID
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

    assert calls == ["consume", "exchange"]
    assert result.slack_team_id == "T123"


async def test_oauth_exchange_rejects_invalid_state(monkeypatch: pytest.MonkeyPatch) -> None:
    class FakeSlackService:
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


@pytest.mark.parametrize("installation_error,status", [(None, 200), ("missing", 404), ("disabled", 409)])
def test_admin_account_link_requires_selected_installation_and_preserves_identity(
    monkeypatch, installation_error, status
):
    bot_id, link_id = uuid4(), uuid4()
    principal_id = canonical_test_user_id("colleague")
    failure = {
        "missing": slack_admin.SlackInstallationNotFoundError("Not installed"),
        "disabled": slack_admin.SlackInstallationDisabledError("Disabled"),
    }
    service = SimpleNamespace(
        require_enabled_installation=AsyncMock(side_effect=failure.get(installation_error)),
        upsert_user_link=AsyncMock(
            return_value=SimpleNamespace(
                id=link_id,
                slack_team_id="T123",
                slack_user_id="U123",
                principal_id=principal_id,
                email="admin@example.com",
                display_name="Admin User",
                archived_at=None,
            )
        ),
    )

    def selected_service(selected_id):
        assert selected_id == bot_id
        return service

    monkeypatch.setattr(slack_admin, "get_slack_integration_service", selected_service)
    body = {
        "slack_team_id": "T123",
        "slack_user_id": "U123",
        "principal_id": principal_id,
        "email": "admin@example.com",
        "display_name": "Admin User",
    }
    response = _api_client(_admin_user()).post(f"/api/v1/admin/slack/user-links?bot_id={bot_id}", json=body)
    assert response.status_code == status
    service.require_enabled_installation.assert_awaited_once_with(tenant_id="tenant-a", slack_team_id="T123")
    if installation_error is None:
        assert response.json() == {
            "id": str(link_id),
            "slack_team_id": "T123",
            "slack_user_id": "U123",
            "principal_id": principal_id,
            "email": "admin@example.com",
            "display_name": "Admin User",
            "is_active": True,
        }
        service.upsert_user_link.assert_awaited_once_with(
            tenant_id="tenant-a",
            slack_team_id="T123",
            slack_user_id="U123",
            principal_id=principal_id,
            email="admin@example.com",
            display_name="Admin User",
            linked_by_user_id=_ADMIN_ID,
        )
    else:
        service.upsert_user_link.assert_not_awaited()
        assert response.json()["detail"] == (
            "Slack workspace installation not found for this bot."
            if installation_error == "missing"
            else "Slack workspace installation is disabled."
        )


def test_current_account_link_rejects_client_supplied_identity(monkeypatch):
    factory = AsyncMock()
    monkeypatch.setattr(slack_admin, "get_slack_integration_service", factory)
    response = _api_client(_admin_user()).post(
        "/api/v1/admin/slack/user-links/me",
        json={
            "slack_team_id": "T123",
            "slack_user_id": "U123",
            "auth0_user_id": "auth0|another-user",
        },
    )
    assert response.status_code == 422
    assert response.json()["detail"][0]["type"] == "extra_forbidden"
    factory.assert_not_called()


@pytest.mark.parametrize("kind,status", [("member", 403), ("machine", 403)])
def test_current_account_link_does_not_downgrade_unauthorized_identities(monkeypatch, kind, status):
    principal = _admin_user()
    if kind == "member":
        principal = principal.model_copy(update={"token_scopes": ()})
    else:
        identity = PrincipalRef(provider="auth0", issuer=_ADMIN_IDENTITY.issuer, subject="worker", kind="service")
        principal = principal.model_copy(update={"identity": identity})
    factory = AsyncMock()
    monkeypatch.setattr(slack_admin, "get_slack_integration_service", factory)
    response = _api_client(principal).post(
        "/api/v1/admin/slack/user-links/me",
        json={
            "slack_team_id": "T123",
            "slack_user_id": "U123",
        },
    )
    assert response.status_code == status
    factory.assert_not_called()


@pytest.mark.parametrize("found,status", [(True, 204), (False, 404)])
def test_unlink_has_empty_success_and_bot_scoped_not_found_response(monkeypatch, found, status):
    bot_id, link_id = uuid4(), uuid4()
    deactivate = AsyncMock(return_value=found)

    def selected_service(selected_id):
        assert selected_id == bot_id
        return SimpleNamespace(deactivate_user_link=deactivate)

    monkeypatch.setattr(slack_admin, "get_slack_integration_service", selected_service)
    response = _api_client(_admin_user()).delete(f"/api/v1/admin/slack/user-links/{link_id}?bot_id={bot_id}")
    assert response.status_code == status
    deactivate.assert_awaited_once_with(tenant_id="tenant-a", link_id=link_id, updated_by_user_id=_ADMIN_ID)
    if found:
        assert response.content == b""
    else:
        assert _denied_body(response) == ("slack_link_not_found", "Slack user link not found for this bot.")


def test_member_cannot_remove_account_links(monkeypatch):
    factory = AsyncMock()
    monkeypatch.setattr(slack_admin, "get_slack_integration_service", factory)
    member = _admin_user().model_copy(update={"token_scopes": ()})
    response = _api_client(member).delete(f"/api/v1/admin/slack/user-links/{uuid4()}")
    assert response.status_code == 403
    assert _denied_body(response) == ("permission_denied", _SLACK_ADMIN_DENIED)
    factory.assert_not_called()


@pytest.mark.parametrize("method", ["get", "put"])
def test_slack_creation_authorization_never_returns_credentials_and_uses_verified_admin(monkeypatch, method):
    expires = datetime(2026, 11, 1, tzinfo=timezone.utc)
    result = SimpleNamespace(
        configured=True,
        slack_team_id="T123",
        expires_at=expires,
        access_token="never-return-access",
        refresh_token="never-return-refresh",
    )
    service = SimpleNamespace(
        get_authorization_status=AsyncMock(return_value=result),
        configure_authorization=AsyncMock(return_value=result),
    )
    monkeypatch.setattr(slack_admin, "SlackAppProvisioningService", lambda: service)
    client = _api_client(_admin_user())
    if method == "get":
        response = client.get("/api/v1/admin/slack/provisioning")
        service.get_authorization_status.assert_awaited_once_with(tenant_id="tenant-a")
    else:
        response = client.put("/api/v1/admin/slack/provisioning", json={"refresh_token": "workspace-refresh"})
        service.configure_authorization.assert_awaited_once_with(
            tenant_id="tenant-a", refresh_token="workspace-refresh", user_id=_ADMIN_ID
        )
    assert response.status_code == 200
    assert response.json() == {"configured": True, "slack_team_id": "T123", "expires_at": "2026-11-01T00:00:00Z"}


def test_slack_provisioning_uses_selected_bot_and_server_owned_callback_routes(monkeypatch):
    bot_id = uuid4()
    provision = AsyncMock(return_value=SimpleNamespace(app_id="A123", stage="configured"))
    monkeypatch.setattr(slack_admin, "SlackAppProvisioningService", lambda: SimpleNamespace(provision_bot=provision))
    response = _api_client(_admin_user()).post(
        f"/api/v1/admin/slack/bots/{bot_id}/provision",
        json={"redirect_uri": "https://app.example.com/slack/oauth/callback", "bot_username": "assistant"},
    )
    assert response.status_code == 200
    assert response.json() == {"app_id": "A123", "status": "ready"}
    provision.assert_awaited_once_with(
        tenant_id="tenant-a",
        bot_id=bot_id,
        user_id=_ADMIN_ID,
        redirect_uri="https://app.example.com/slack/oauth/callback",
        bot_username="assistant",
        event_request_url=f"http://testserver/api/v1/slack/tenants/tenant-a/events?bot_id={bot_id}",
        command_request_url=f"http://testserver/api/v1/slack/tenants/tenant-a/commands?bot_id={bot_id}",
        interactivity_request_url=f"http://testserver/api/v1/slack/tenants/tenant-a/interactivity?bot_id={bot_id}",
    )


@pytest.mark.parametrize(
    "error,status",
    [
        (slack_admin.SlackProvisioningNotConfiguredError("Connect Slack creation authorization first."), 409),
        (slack_admin.SlackProvisioningConflictError("Slack app creation is pending or uncertain."), 409),
        (slack_admin.SlackProvisioningError("Slack provisioning failed: invalid_manifest."), 502),
        (ValueError("Automatic Slack setup requires public HTTPS callback URLs."), 400),
    ],
)
def test_slack_provisioning_surfaces_actionable_provider_or_setup_failure(monkeypatch, error, status):
    provision = AsyncMock(side_effect=error)
    monkeypatch.setattr(slack_admin, "SlackAppProvisioningService", lambda: SimpleNamespace(provision_bot=provision))
    response = _api_client(_admin_user()).post(
        f"/api/v1/admin/slack/bots/{uuid4()}/provision",
        json={"redirect_uri": "https://app.example.com/slack/oauth/callback", "bot_username": "assistant"},
    )
    assert response.status_code == status
    assert _denied_body(response)[1] == str(error)


@pytest.mark.parametrize("operation", ["read", "authorize", "create"])
def test_members_cannot_manage_slack_creation_authority_or_create_apps(monkeypatch, operation):
    factory = AsyncMock()
    monkeypatch.setattr(slack_admin, "SlackAppProvisioningService", factory)
    client = _api_client(_admin_user().model_copy(update={"token_scopes": ()}))
    if operation == "read":
        response = client.get("/api/v1/admin/slack/provisioning")
    elif operation == "authorize":
        response = client.put("/api/v1/admin/slack/provisioning", json={"refresh_token": "workspace-refresh"})
    else:
        response = client.post(
            f"/api/v1/admin/slack/bots/{uuid4()}/provision",
            json={"redirect_uri": "https://app.example.com/slack/oauth/callback", "bot_username": "assistant"},
        )
    assert response.status_code == 403
    expected_code = "tenant_admin_required" if operation == "read" else "permission_denied"
    assert _denied_body(response) == (expected_code, _SLACK_ADMIN_DENIED)
    factory.assert_not_called()


def test_slack_provisioning_rejects_client_callback_injection_before_service(monkeypatch):
    factory = AsyncMock()
    monkeypatch.setattr(slack_admin, "SlackAppProvisioningService", factory)
    response = _api_client(_admin_user()).post(
        f"/api/v1/admin/slack/bots/{uuid4()}/provision",
        json={
            "redirect_uri": "https://app.example.com/slack/oauth/callback",
            "command_request_url": "https://another.example/capture",
            "bot_username": "assistant",
        },
    )
    assert response.status_code == 422
    assert response.json()["detail"][0]["type"] == "extra_forbidden"
    factory.assert_not_called()


@pytest.mark.parametrize("username", [None, "Pic", "two words", "/pic", "p" * 81])
def test_provisioning_rejects_missing_or_invalid_slack_username_before_service(monkeypatch, username):
    factory = AsyncMock()
    monkeypatch.setattr(slack_admin, "SlackAppProvisioningService", factory)
    body = {"redirect_uri": "https://app.example.com/slack/oauth/callback"}
    if username is not None:
        body["bot_username"] = username
    response = _api_client(_admin_user()).post(f"/api/v1/admin/slack/bots/{uuid4()}/provision", json=body)
    assert response.status_code == 422
    assert response.json()["detail"][0]["loc"] == ["body", "bot_username"]
    factory.assert_not_called()


@pytest.mark.parametrize("scope,expected_status", [("app_mentions:read", 201), ("app_mentions.read", 422)])
def test_mention_only_bot_creation_preserves_canonical_slack_scope_and_rejects_slug_alias(
    monkeypatch, scope, expected_status
):
    payload = {
        "agent_id": "agent-selected",
        "name": "Mention assistant",
        "commands": [],
        "bot_scopes": ["chat:write", scope],
        "is_active": True,
    }
    save = AsyncMock(return_value=SimpleNamespace(id=uuid4(), **payload))
    factory = Mock(return_value=SimpleNamespace(save_bot=save))
    monkeypatch.setattr(slack_admin, "get_slack_integration_service", factory)
    appearance = AsyncMock(return_value=SimpleNamespace(display_name="Mention assistant"))
    monkeypatch.setattr(slack_admin.SlackAppProvisioningService, "get_bot_appearance", appearance)
    response = _api_client(_admin_user()).post("/api/v1/admin/slack/bots", json=payload)
    assert response.status_code == expected_status
    if expected_status == 201:
        assert response.json()["commands"] == []
        assert response.json()["bot_scopes"] == ["chat:write", "app_mentions:read"]
        save.assert_awaited_once_with(tenant_id="tenant-a", updated_by_user_id=_ADMIN_ID, **payload)
    else:
        assert response.json()["detail"][0]["loc"] == ["body", "bot_scopes", 1]
        assert response.json()["detail"][0]["type"] == "string_pattern_mismatch"
        factory.assert_not_called()
        save.assert_not_awaited()


@pytest.mark.parametrize("scopes", [[], ["chat:write", "users:read"]])
@pytest.mark.parametrize("active", [False, True])
def test_bot_update_preserves_empty_or_configured_scopes(monkeypatch, scopes, active):
    bot_id = uuid4()
    payload = {
        "agent_id": "agent-selected",
        "name": "Support assistant",
        "commands": [],
        "bot_scopes": scopes,
        "is_active": active,
    }
    save = AsyncMock(return_value=SimpleNamespace(id=bot_id, **payload))
    factory = Mock(return_value=SimpleNamespace(save_bot=save))
    monkeypatch.setattr(slack_admin, "get_slack_integration_service", factory)
    monkeypatch.setattr(
        slack_admin.SlackAppProvisioningService,
        "get_bot_appearance",
        AsyncMock(return_value=SimpleNamespace(display_name="Support assistant")),
    )

    response = _api_client(_admin_user()).put(f"/api/v1/admin/slack/bots/{bot_id}", json=payload)

    assert response.status_code == 200
    assert response.json()["bot_scopes"] == scopes
    assert response.json()["is_active"] is active
    factory.assert_called_once_with(bot_id)
    save.assert_awaited_once_with(tenant_id="tenant-a", updated_by_user_id=_ADMIN_ID, **payload)


@pytest.mark.parametrize("scopes", [None, "chat:write", [""], ["app_mentions.read"], ["chat:write", "chat:write"]])
def test_bot_update_rejects_invalid_scopes_before_saving(monkeypatch, scopes):
    factory = Mock()
    monkeypatch.setattr(slack_admin, "get_slack_integration_service", factory)
    response = _api_client(_admin_user()).put(
        f"/api/v1/admin/slack/bots/{uuid4()}",
        json={"agent_id": "agent-selected", "name": "Support assistant", "bot_scopes": scopes},
    )
    assert response.status_code == 422
    assert response.json()["detail"][0]["loc"][:2] == ["body", "bot_scopes"]
    factory.assert_not_called()


def test_bot_creation_still_requires_a_scope(monkeypatch):
    factory = Mock()
    monkeypatch.setattr(slack_admin, "get_slack_integration_service", factory)
    response = _api_client(_admin_user()).post(
        "/api/v1/admin/slack/bots",
        json={"agent_id": "agent-selected", "name": "Support assistant", "bot_scopes": []},
    )
    assert response.status_code == 422
    factory.assert_not_called()


def test_bot_icon_upload_and_display_name_use_authenticated_tenant(monkeypatch):
    bot_id = uuid4()
    appearance = slack_admin.SlackBotAppearance(display_name="Pic", image_data_url=None)
    service = SimpleNamespace(
        set_bot_icon=AsyncMock(return_value=appearance), set_bot_display_name=AsyncMock(return_value=appearance)
    )
    monkeypatch.setattr(slack_admin, "SlackAppProvisioningService", lambda: service)
    client = _api_client(_admin_user())
    response = client.put(
        f"/api/v1/admin/slack/bots/{bot_id}/icon", files={"image": ("pic.png", b"image-bytes", "image/png")}
    )
    assert response.status_code == 200
    assert response.json() == {"display_name": "Pic", "image_data_url": None}
    service.set_bot_icon.assert_awaited_once_with(
        tenant_id="tenant-a", bot_id=bot_id, user_id=_ADMIN_ID, content=b"image-bytes"
    )
    response = client.put(f"/api/v1/admin/slack/bots/{bot_id}/appearance", json={"display_name": "Pic"})
    assert response.status_code == 200
    service.set_bot_display_name.assert_awaited_once_with(
        tenant_id="tenant-a", bot_id=bot_id, user_id=_ADMIN_ID, display_name="Pic"
    )
    response = client.put(
        f"/api/v1/admin/slack/bots/{bot_id}/appearance", json={"display_name": "Pic", "app_id": "AOTHER"}
    )
    assert response.status_code == 422
    assert response.json()["detail"][0]["type"] == "extra_forbidden"


@pytest.mark.parametrize("operation", ["appearance_read", "name", "icon"])
def test_members_cannot_read_or_change_slack_bot_appearance(monkeypatch, operation):
    factory = Mock()
    monkeypatch.setattr(slack_admin, "SlackAppProvisioningService", factory)
    client = _api_client(_admin_user().model_copy(update={"token_scopes": ()}))
    path = f"/api/v1/admin/slack/bots/{uuid4()}"
    if operation == "appearance_read":
        response = client.get(path + "/appearance")
    elif operation == "name":
        response = client.put(path + "/appearance", json={"display_name": "Pic"})
    else:
        response = client.put(path + "/icon", files={"image": ("pic.png", b"image", "image/png")})
    assert response.status_code == 403
    expected_code = "tenant_admin_required" if operation == "appearance_read" else "permission_denied"
    assert _denied_body(response) == (expected_code, _SLACK_ADMIN_DENIED)
    factory.assert_not_called()
