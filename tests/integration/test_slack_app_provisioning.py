"""Real persistence protects app identity and single-use Slack creation authorization."""

import asyncio
from collections import Counter
from datetime import timedelta
import json
import uuid

import httpx
import pytest
import sqlalchemy as sa

from config.settings import settings
from framework.database.connection import get_async_session
from framework.database.migration_models import Agent, SlackBot, TenantIntegrationModel
from framework.services.slack_app_provisioning_service import (
    AUTHORIZATION_FIELD,
    AUTHORIZATION_INTEGRATION_ID,
    SlackAppCreationUncertainError,
    SlackAppProvisioningService,
    SlackAuthorizationState,
    SlackProvisioningConflictError,
    SlackProvisioningError,
    SlackProvisioningNotConfiguredError,
)
from framework.services.slack_integration_service import SlackIntegrationService
from framework.utils.datetime_utils import utc_now_aware
from framework.utils.encryption import get_encryption_service

pytestmark = [pytest.mark.integration, pytest.mark.database]


async def create_bot():
    agent_id, bot_id = str(uuid.uuid4()), uuid.uuid4()
    async with get_async_session() as session:
        session.add(Agent(id=agent_id, name=f"Provision {agent_id}"))
        await session.flush()
        session.add(
            SlackBot(
                id=bot_id,
                agent_id=agent_id,
                name="Research assistant",
                commands=["/research", "/summarize"],
                bot_scopes=["commands", "chat:write"],
                encrypted_credentials={},
                credentials_metadata={},
                is_active=True,
            )
        )
        await session.commit()
    return bot_id


def provision_args(tenant_id, bot_id):
    return {
        "tenant_id": tenant_id,
        "bot_id": bot_id,
        "user_id": "verified-admin",
        "redirect_uri": "http://localhost:8081/slack/oauth/callback",
        "command_request_url": f"https://agents.example.test/slack/commands?bot_id={bot_id}",
        "interactivity_request_url": f"https://agents.example.test/slack/interactivity?bot_id={bot_id}",
    }


def rotation_response(*, expiry=None, suffix="1"):
    return {
        "ok": True,
        "token": f"opaque-access-secret-{suffix}",
        "refresh_token": f"opaque-refresh-secret-{suffix}",
        "team_id": "T12345",
        "user_id": "U12345",
        "exp": int((expiry or (utc_now_aware() + timedelta(hours=12))).timestamp()),
    }


@pytest.fixture(autouse=True)
async def isolated_authorization(processing_tenant, monkeypatch):
    monkeypatch.setenv("ENCRYPTION_KEY", "0" * 64)
    get_encryption_service.cache_clear()
    async with get_async_session() as session:
        await session.execute(
            sa.delete(TenantIntegrationModel).where(
                TenantIntegrationModel.integration_id == AUTHORIZATION_INTEGRATION_ID
            )
        )
        await session.commit()
    yield
    async with get_async_session() as session:
        await session.execute(
            sa.delete(TenantIntegrationModel).where(
                TenantIntegrationModel.integration_id == AUTHORIZATION_INTEGRATION_ID
            )
        )
        await session.commit()


async def test_refresh_persists_before_create_and_configuration_resumes_same_app(processing_tenant, monkeypatch):
    monkeypatch.setattr(settings, "SLACK_USER_SCOPES", "users:read.email,users:read")
    bot_id = await create_bot()
    methods = Counter()
    manifests = []

    async def slack(request):
        method = request.url.path.split("/")[-1]
        methods[method] += 1
        body = json.loads(request.content)
        if "manifest" in body:
            assert isinstance(body["manifest"], str)
            body["manifest"] = json.loads(body["manifest"])
        if method == "tooling.tokens.rotate":
            assert body["refresh_token"] == ("bootstrap-refresh" if methods[method] == 1 else "opaque-refresh-secret-1")
            return httpx.Response(
                200,
                json=rotation_response(
                    expiry=utc_now_aware() + timedelta(minutes=1) if methods[method] == 1 else None,
                    suffix=str(methods[method]),
                ),
            )
        assert request.headers["Authorization"] == "Bearer opaque-access-secret-2"
        if method == "apps.manifest.validate":
            assert len(body["manifest"]["features"]["slash_commands"]) == 2
            assert body["manifest"]["display_information"]["name"] == "Research assistant"
            assert body["manifest"]["features"]["bot_user"]["display_name"] == "research"
            assert body["manifest"]["oauth_config"]["scopes"] == {
                "bot": ["commands", "chat:write"],
                "user": ["users:read.email", "users:read"],
            }
        elif method == "apps.manifest.create":
            if methods[method] == 1:
                return httpx.Response(429, json={"ok": False, "error": "ratelimited"})
            async with get_async_session() as session:
                row = (await session.execute(sa.select(TenantIntegrationModel))).scalar_one()
                state = SlackAuthorizationState.model_validate_json(
                    get_encryption_service().decrypt(row.encrypted_credentials[AUTHORIZATION_FIELD])
                )
                assert state.refresh_token == "opaque-refresh-secret-2"
                assert "opaque-refresh-secret" not in json.dumps(row.encrypted_credentials)
                bot = await session.get(SlackBot, bot_id)
                assert bot.credentials_metadata["provisioning"]["stage"] == "creating"
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "app_id": "A12345",
                    "credentials": {
                        "client_id": "123.456",
                        "client_secret": "client-secret",
                        "signing_secret": "sign-secret",
                    },
                },
            )
        elif method == "apps.manifest.update":
            assert body["app_id"] == "A12345"
            # Callback verification is allowed only after its signing secret is durable.
            credentials = await SlackIntegrationService(bot_id=bot_id).get_app_credentials(tenant_id=processing_tenant)
            assert credentials.signing_secret == "sign-secret"
            manifests.append(body["manifest"])
            if methods[method] == 1:
                return httpx.Response(200, json={"ok": False, "error": "ratelimited"})
        return httpx.Response(200, json={"ok": True})

    service = SlackAppProvisioningService(transport=httpx.MockTransport(slack))
    assert (await service.get_authorization_status(tenant_id=processing_tenant)).configured is False
    status = await service.configure_authorization(
        tenant_id=processing_tenant, refresh_token="bootstrap-refresh", user_id="verified-admin"
    )
    assert (status.configured, status.slack_team_id, status.access_token_last_four) == (True, "T12345", "et-1")
    assert "opaque-access" not in status.model_dump_json()
    with pytest.raises(SlackProvisioningError, match="ratelimited"):
        await service.provision_bot(**provision_args(processing_tenant, bot_id))
    assert (await service.get_bot_status(tenant_id=processing_tenant, bot_id=bot_id)).stage == "creation_failed"
    with pytest.raises(SlackProvisioningError, match="ratelimited"):
        await service.provision_bot(**provision_args(processing_tenant, bot_id))
    bot_settings = await SlackIntegrationService(bot_id=bot_id).get_app_settings(tenant_id=processing_tenant)
    assert bot_settings.provisioning.stage == "created"
    assert bot_settings.provisioning.app_id == "A12345"
    assert (await service.get_bot_status(tenant_id=processing_tenant, bot_id=bot_id)).stage == "created"
    result = await service.provision_bot(**provision_args(processing_tenant, bot_id))
    assert (result.app_id, result.stage) == ("A12345", "configured")
    assert methods == Counter(
        {"tooling.tokens.rotate": 2, "apps.manifest.validate": 2, "apps.manifest.create": 2, "apps.manifest.update": 2}
    )
    assert [command["command"] for command in manifests[-1]["features"]["slash_commands"]] == [
        "/research",
        "/summarize",
    ]
    assert manifests[-1]["settings"] == {
        "socket_mode_enabled": False,
        "interactivity": {
            "is_enabled": True,
            "request_url": provision_args(processing_tenant, bot_id)["interactivity_request_url"],
        },
    }
    assert "event_subscriptions" not in manifests[-1]["settings"]


@pytest.mark.parametrize("failure", ["timeout", "cancel", "fatal_error", "internal_error", "new_vendor_error"])
async def test_concurrent_and_uncertain_creation_never_create_another_app(processing_tenant, failure):
    bot_id = await create_bot()
    entered, release = asyncio.Event(), asyncio.Event()
    methods = Counter()

    async def slack(request):
        method = request.url.path.split("/")[-1]
        methods[method] += 1
        if method == "tooling.tokens.rotate":
            return httpx.Response(200, json=rotation_response())
        if method == "apps.manifest.create":
            entered.set()
            await release.wait()
            if failure in {"fatal_error", "internal_error", "new_vendor_error"}:
                return httpx.Response(200, json={"ok": False, "error": failure})
            raise httpx.ReadTimeout("secret values must not leak", request=request)
        return httpx.Response(200, json={"ok": True})

    service = SlackAppProvisioningService(transport=httpx.MockTransport(slack))
    await service.configure_authorization(
        tenant_id=processing_tenant, refresh_token="bootstrap-refresh", user_id="verified-admin"
    )
    first = asyncio.create_task(service.provision_bot(**provision_args(processing_tenant, bot_id)))
    await asyncio.wait_for(entered.wait(), 10)
    try:
        with pytest.raises(SlackAppCreationUncertainError, match="pending or uncertain"):
            await service.provision_bot(**provision_args(processing_tenant, bot_id))
    finally:
        if failure == "cancel":
            first.cancel()
        release.set()
    if failure == "cancel":
        with pytest.raises(asyncio.CancelledError):
            await first
    else:
        with pytest.raises(SlackAppCreationUncertainError, match="could not be confirmed"):
            await first
    with pytest.raises(SlackAppCreationUncertainError, match="pending or uncertain"):
        await service.provision_bot(**provision_args(processing_tenant, bot_id))
    assert methods == Counter({"tooling.tokens.rotate": 1, "apps.manifest.validate": 1, "apps.manifest.create": 1})
    assert (await service.get_bot_status(tenant_id=processing_tenant, bot_id=bot_id)).stage == "creation_unknown"


async def test_uncertain_rotation_fails_closed_and_manual_apps_are_not_reconfigured(processing_tenant):
    bot_id = await create_bot()
    methods = Counter()

    async def slack(request):
        method = request.url.path.split("/")[-1]
        methods[method] += 1
        if methods[method] == 1:
            return httpx.Response(200, json=rotation_response(expiry=utc_now_aware() + timedelta(minutes=1)))
        raise httpx.ReadTimeout("opaque-refresh-secret-1", request=request)

    service = SlackAppProvisioningService(transport=httpx.MockTransport(slack))
    await service.configure_authorization(
        tenant_id=processing_tenant, refresh_token="bootstrap-refresh", user_id="verified-admin"
    )
    with pytest.raises(SlackProvisioningError, match="confirmed provisioning response"):
        await service.provision_bot(**provision_args(processing_tenant, bot_id))
    with pytest.raises(SlackProvisioningNotConfiguredError, match="Replace Slack creation authorization"):
        await service.provision_bot(**provision_args(processing_tenant, bot_id))
    assert methods == Counter({"tooling.tokens.rotate": 2})

    service = SlackAppProvisioningService(
        transport=httpx.MockTransport(
            lambda _request: httpx.Response(200, json=rotation_response(expiry=utc_now_aware() + timedelta(minutes=1)))
        )
    )
    await service.configure_authorization(
        tenant_id=processing_tenant, refresh_token="replacement-refresh", user_id="verified-admin"
    )
    await SlackIntegrationService(bot_id=bot_id).save_app_settings(
        tenant_id=processing_tenant,
        client_id=f"manual-{bot_id}",
        client_secret="manual-secret",
        signing_secret="manual-sign",
        updated_by_user_id="verified-admin",
    )

    def forbid_slack(_request):
        raise AssertionError("Rejected bot requests must not rotate credentials or call Slack.")

    service = SlackAppProvisioningService(transport=httpx.MockTransport(forbid_slack))
    with pytest.raises(ValueError, match="Slack bot not found"):
        await service.provision_bot(**provision_args(processing_tenant, uuid.uuid4()))
    with pytest.raises(SlackProvisioningConflictError, match="manually configured"):
        await service.provision_bot(**provision_args(processing_tenant, bot_id))
    credentials = await SlackIntegrationService(bot_id=bot_id).get_app_credentials(tenant_id=processing_tenant)
    assert credentials.client_id == f"manual-{bot_id}"


async def test_manual_takeover_during_create_preserves_credentials_and_reports_created_app(processing_tenant):
    bot_id = await create_bot()
    entered, release = asyncio.Event(), asyncio.Event()
    methods = Counter()

    async def slack(request):
        method = request.url.path.split("/")[-1]
        methods[method] += 1
        if method == "tooling.tokens.rotate":
            return httpx.Response(200, json=rotation_response())
        if method == "apps.manifest.create":
            entered.set()
            await release.wait()
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "app_id": "A12345",
                    "credentials": {
                        "client_id": "new-client",
                        "client_secret": "new-secret",
                        "signing_secret": "new-sign",
                    },
                },
            )
        return httpx.Response(200, json={"ok": True})

    service = SlackAppProvisioningService(transport=httpx.MockTransport(slack))
    await service.configure_authorization(
        tenant_id=processing_tenant, refresh_token="bootstrap-refresh", user_id="verified-admin"
    )
    first = asyncio.create_task(service.provision_bot(**provision_args(processing_tenant, bot_id)))
    await asyncio.wait_for(entered.wait(), 10)
    try:
        await SlackIntegrationService(bot_id=bot_id).save_app_settings(
            tenant_id=processing_tenant,
            client_id=f"manual-{bot_id}",
            client_secret="manual-secret",
            signing_secret="manual-sign",
            updated_by_user_id="other-admin",
        )
    finally:
        release.set()
    with pytest.raises(SlackProvisioningConflictError, match="Review newly created Slack app A12345"):
        await first
    bot_settings = await SlackIntegrationService(bot_id=bot_id).get_app_settings(tenant_id=processing_tenant)
    assert bot_settings.client_id == f"manual-{bot_id}"
    assert bot_settings.provisioning is None
    credentials = await SlackIntegrationService(bot_id=bot_id).get_app_credentials(tenant_id=processing_tenant)
    assert (credentials.client_secret, credentials.signing_secret) == ("manual-secret", "manual-sign")
    async with get_async_session() as session:
        bot = await session.get(SlackBot, bot_id)
        assert bot.updated_by_user_id == "other-admin"
    assert methods == Counter({"tooling.tokens.rotate": 1, "apps.manifest.validate": 1, "apps.manifest.create": 1})
    with pytest.raises(SlackProvisioningConflictError, match="manually configured"):
        await service.provision_bot(**provision_args(processing_tenant, bot_id))


async def test_explicit_replacement_fences_stale_rotation_completion(processing_tenant):
    entered, release = asyncio.Event(), asyncio.Event()
    rotations = 0

    async def slack(request):
        nonlocal rotations
        assert request.url.path.endswith("tooling.tokens.rotate")
        rotations += 1
        number = rotations
        if number == 2:
            entered.set()
            await release.wait()
        return httpx.Response(200, json=rotation_response(suffix=str(number)))

    service = SlackAppProvisioningService(transport=httpx.MockTransport(slack))
    await service.configure_authorization(
        tenant_id=processing_tenant, refresh_token="bootstrap-refresh", user_id="verified-admin"
    )
    stale = asyncio.create_task(
        service.configure_authorization(
            tenant_id=processing_tenant, refresh_token="stalled-replacement", user_id="verified-admin"
        )
    )
    await asyncio.wait_for(entered.wait(), 10)
    try:
        with pytest.raises(SlackProvisioningConflictError, match="being updated"):
            await service.configure_authorization(
                tenant_id=processing_tenant, refresh_token="replacement-refresh", user_id="other-admin"
            )
        async with get_async_session() as session:
            await session.execute(
                sa.update(TenantIntegrationModel)
                .where(TenantIntegrationModel.integration_id == AUTHORIZATION_INTEGRATION_ID)
                .values(last_tested_at=utc_now_aware() - timedelta(minutes=1))
            )
            await session.commit()
        await service.configure_authorization(
            tenant_id=processing_tenant, refresh_token="replacement-refresh", user_id="other-admin"
        )
    finally:
        release.set()
    with pytest.raises(SlackProvisioningConflictError, match="replaced by another setup request"):
        await stale
    async with get_async_session() as session:
        row = (await session.execute(sa.select(TenantIntegrationModel))).scalar_one()
        state = SlackAuthorizationState.model_validate_json(
            get_encryption_service().decrypt(row.encrypted_credentials[AUTHORIZATION_FIELD])
        )
        assert (state.access_token, state.refresh_token) == ("opaque-access-secret-3", "opaque-refresh-secret-3")
        assert row.updated_by_user_id == "other-admin"
    assert rotations == 3
