"""Real persistence protects app identity and single-use Slack creation authorization.

Each scenario owns its tenant: provisioning-only agents must not leak into later runtime bootstraps.
"""

import asyncio
from collections import Counter
from datetime import timedelta
from io import BytesIO
import json
from urllib.parse import parse_qsl
import uuid

import httpx
from PIL import Image
import pytest
import sqlalchemy as sa

from agentflow_core.config.settings import settings
from agentflow_core.connections.key_provider import get_key_provider
from agentflow_core.connections.store import open_connection_secret, stored_workspace_connection
from agentflow_core.database.connection import get_async_session
from agentflow_core.database.migration_models import Agent, ConnectionModel, SlackBot, SlackInstallation
from agentflow_core.settings.tenant_config_service import set_agent_display_name_override
from agentflow_core.slack.app_provisioning import (
    AUTHORIZATION_INTEGRATION_ID,
    SlackAppCreationUncertainError,
    SlackAppProvisioningService,
    SlackAuthorizationState,
    SlackProvisioningConflictError,
    SlackProvisioningError,
    SlackProvisioningNotConfiguredError,
)
from agentflow_core.slack.slack_integration_service import SlackIntegrationService
from agentflow_core.utils.datetime_utils import utc_now_aware

pytestmark = [pytest.mark.integration, pytest.mark.database]


async def create_bot():
    agent_id, bot_id = str(uuid.uuid4()), uuid.uuid4()
    async with get_async_session() as session:
        session.add(Agent(id=agent_id, name="AnalystAgent", extra_metadata={"label": "Analyst"}))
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
        "bot_username": "research",
        "event_request_url": f"https://agents.example.test/slack/events?bot_id={bot_id}",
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


async def _delete_authorization() -> None:
    async with get_async_session() as session:
        await session.execute(
            sa.delete(ConnectionModel).where(
                ConnectionModel.owner_kind == "workspace", ConnectionModel.provider_id == AUTHORIZATION_INTEGRATION_ID
            )
        )
        await session.commit()


async def _stored_authorization() -> tuple[SlackAuthorizationState, str]:
    """The stored authorization and its sealed ciphertext."""
    async with get_async_session() as session:
        record = await stored_workspace_connection(session, provider_id=AUTHORIZATION_INTEGRATION_ID)
    assert record is not None
    return SlackAuthorizationState.model_validate_json(open_connection_secret(record)), str(record.secret_ciphertext)


async def _slack_callback_read(read):
    """Slack verifies a callback with its own inbound request, so the stub reads on a separate task."""
    return await asyncio.create_task(read)


@pytest.fixture(autouse=True)
async def isolated_authorization(owned_tenant, monkeypatch):
    monkeypatch.setenv("ENCRYPTION_KEY", "0" * 64)
    get_key_provider.cache_clear()
    await _delete_authorization()
    yield
    await _delete_authorization()
    get_key_provider.cache_clear()


async def test_refresh_persists_before_create_and_configuration_resumes_same_app(owned_tenant, monkeypatch):
    monkeypatch.setattr(settings, "SLACK_USER_SCOPES", "users:read.email,users:read")
    monkeypatch.setattr(settings, "SLACK_USER_LINK_REDIRECT_URIS", "https://app.example.com/slack/user-callback")
    bot_id = await create_bot()
    methods = Counter()
    manifests = []

    async def slack(request):
        method = request.url.path.split("/")[-1]
        methods[method] += 1
        assert request.headers["content-type"] == "application/x-www-form-urlencoded"
        body = dict(parse_qsl(request.content.decode(), strict_parsing=True))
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
            assert body["manifest"]["features"]["bot_user"]["display_name"] == "Analyst Agent"
            assert body["manifest"]["oauth_config"]["scopes"] == {
                "bot": ["commands", "chat:write"],
                "user": ["users:read.email", "users:read"],
            }
            # Any bot installed in a workspace serves its members' self-link, so its app accepts that callback.
            assert body["manifest"]["oauth_config"]["redirect_urls"] == [
                "http://localhost:8081/slack/oauth/callback",
                "https://app.example.com/slack/user-callback",
            ]
        elif method == "apps.manifest.create":
            if methods[method] == 1:
                return httpx.Response(429, json={"ok": False, "error": "ratelimited"})
            state, ciphertext = await _stored_authorization()
            assert state.refresh_token == "opaque-refresh-secret-2"
            assert "opaque-refresh-secret" not in ciphertext
            async with get_async_session() as session:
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
            credentials = await _slack_callback_read(
                SlackIntegrationService(bot_id=bot_id).get_app_credentials(tenant_id=owned_tenant)
            )
            assert credentials.signing_secret == "sign-secret"
            manifests.append(body["manifest"])
            if methods[method] == 1:
                return httpx.Response(200, json={"ok": False, "error": "ratelimited"})
        return httpx.Response(200, json={"ok": True})

    service = SlackAppProvisioningService(transport=httpx.MockTransport(slack))
    assert (await service.get_authorization_status(tenant_id=owned_tenant)).configured is False
    status = await service.configure_authorization(
        tenant_id=owned_tenant, refresh_token="bootstrap-refresh", user_id="verified-admin"
    )
    assert (status.configured, status.slack_team_id, status.access_token_last_four) == (True, "T12345", "et-1")
    assert "opaque-access" not in status.model_dump_json()
    with pytest.raises(SlackProvisioningError, match="ratelimited"):
        await service.provision_bot(**provision_args(owned_tenant, bot_id))
    assert (await service.get_bot_status(tenant_id=owned_tenant, bot_id=bot_id)).stage == "creation_failed"
    with pytest.raises(SlackProvisioningError, match="ratelimited"):
        await service.provision_bot(**provision_args(owned_tenant, bot_id))
    bot_settings = await SlackIntegrationService(bot_id=bot_id).get_app_settings(tenant_id=owned_tenant)
    assert bot_settings.provisioning.stage == "created"
    assert bot_settings.provisioning.app_id == "A12345"
    assert (await service.get_bot_status(tenant_id=owned_tenant, bot_id=bot_id)).stage == "created"
    result = await service.provision_bot(**provision_args(owned_tenant, bot_id))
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
            "request_url": provision_args(owned_tenant, bot_id)["interactivity_request_url"],
        },
    }
    assert "event_subscriptions" not in manifests[-1]["settings"]


@pytest.mark.parametrize("failure", ["timeout", "cancel", "fatal_error", "internal_error", "new_vendor_error"])
async def test_concurrent_and_uncertain_creation_never_create_another_app(owned_tenant, failure):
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
        tenant_id=owned_tenant, refresh_token="bootstrap-refresh", user_id="verified-admin"
    )
    first = asyncio.create_task(service.provision_bot(**provision_args(owned_tenant, bot_id)))
    await asyncio.wait_for(entered.wait(), 10)
    try:
        with pytest.raises(SlackAppCreationUncertainError, match="pending or uncertain"):
            await service.provision_bot(**provision_args(owned_tenant, bot_id))
        if failure == "timeout":
            bot_service = SlackIntegrationService(bot_id=bot_id)
            bot = await bot_service.require_bot(tenant_id=owned_tenant)
            with pytest.raises(ValueError, match="creation is in progress"):
                await bot_service.save_bot(
                    tenant_id=owned_tenant,
                    agent_id=bot.agent_id,
                    name="Changed during creation",
                    commands=bot.commands,
                    bot_scopes=bot.bot_scopes,
                    is_active=True,
                    updated_by_user_id="other-admin",
                )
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
        await service.provision_bot(**provision_args(owned_tenant, bot_id))
    assert methods == Counter({"tooling.tokens.rotate": 1, "apps.manifest.validate": 1, "apps.manifest.create": 1})
    assert (await service.get_bot_status(tenant_id=owned_tenant, bot_id=bot_id)).stage == "creation_unknown"


async def test_uncertain_rotation_fails_closed_and_manual_apps_are_not_reconfigured(owned_tenant):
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
        tenant_id=owned_tenant, refresh_token="bootstrap-refresh", user_id="verified-admin"
    )
    with pytest.raises(SlackProvisioningError, match="confirmed provisioning response"):
        await service.provision_bot(**provision_args(owned_tenant, bot_id))
    with pytest.raises(SlackProvisioningNotConfiguredError, match="Replace Slack creation authorization"):
        await service.provision_bot(**provision_args(owned_tenant, bot_id))
    assert methods == Counter({"tooling.tokens.rotate": 2})

    service = SlackAppProvisioningService(
        transport=httpx.MockTransport(
            lambda _request: httpx.Response(200, json=rotation_response(expiry=utc_now_aware() + timedelta(minutes=1)))
        )
    )
    await service.configure_authorization(
        tenant_id=owned_tenant, refresh_token="replacement-refresh", user_id="verified-admin"
    )
    await SlackIntegrationService(bot_id=bot_id).save_app_settings(
        tenant_id=owned_tenant,
        client_id=f"manual-{bot_id}",
        client_secret="manual-secret",
        signing_secret="manual-sign",
        updated_by_user_id="verified-admin",
    )

    def forbid_slack(_request):
        raise AssertionError("Rejected bot requests must not rotate credentials or call Slack.")

    service = SlackAppProvisioningService(transport=httpx.MockTransport(forbid_slack))
    with pytest.raises(ValueError, match="Slack bot not found"):
        await service.provision_bot(**provision_args(owned_tenant, uuid.uuid4()))
    with pytest.raises(SlackProvisioningConflictError, match="manually configured"):
        await service.provision_bot(**provision_args(owned_tenant, bot_id))
    credentials = await SlackIntegrationService(bot_id=bot_id).get_app_credentials(tenant_id=owned_tenant)
    assert credentials.client_id == f"manual-{bot_id}"


async def test_manual_takeover_during_create_preserves_credentials_and_reports_created_app(owned_tenant):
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
        tenant_id=owned_tenant, refresh_token="bootstrap-refresh", user_id="verified-admin"
    )
    first = asyncio.create_task(service.provision_bot(**provision_args(owned_tenant, bot_id)))
    await asyncio.wait_for(entered.wait(), 10)
    try:
        await SlackIntegrationService(bot_id=bot_id).save_app_settings(
            tenant_id=owned_tenant,
            client_id=f"manual-{bot_id}",
            client_secret="manual-secret",
            signing_secret="manual-sign",
            updated_by_user_id="other-admin",
        )
    finally:
        release.set()
    with pytest.raises(SlackProvisioningConflictError, match="Review newly created Slack app A12345"):
        await first
    bot_settings = await SlackIntegrationService(bot_id=bot_id).get_app_settings(tenant_id=owned_tenant)
    assert bot_settings.client_id == f"manual-{bot_id}"
    assert bot_settings.provisioning is None
    credentials = await SlackIntegrationService(bot_id=bot_id).get_app_credentials(tenant_id=owned_tenant)
    assert (credentials.client_secret, credentials.signing_secret) == ("manual-secret", "manual-sign")
    async with get_async_session() as session:
        bot = await session.get(SlackBot, bot_id)
        assert bot.updated_by_user_id == "other-admin"
    assert methods == Counter({"tooling.tokens.rotate": 1, "apps.manifest.validate": 1, "apps.manifest.create": 1})
    with pytest.raises(SlackProvisioningConflictError, match="manually configured"):
        await service.provision_bot(**provision_args(owned_tenant, bot_id))


async def test_explicit_replacement_fences_stale_rotation_completion(owned_tenant):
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
        tenant_id=owned_tenant, refresh_token="bootstrap-refresh", user_id="verified-admin"
    )
    stale = asyncio.create_task(
        service.configure_authorization(
            tenant_id=owned_tenant, refresh_token="stalled-replacement", user_id="verified-admin"
        )
    )
    await asyncio.wait_for(entered.wait(), 10)
    try:
        with pytest.raises(SlackProvisioningConflictError, match="being updated"):
            await service.configure_authorization(
                tenant_id=owned_tenant, refresh_token="replacement-refresh", user_id="other-admin"
            )
        async with get_async_session() as session:
            await session.execute(
                sa.update(ConnectionModel)
                .where(
                    ConnectionModel.owner_kind == "workspace",
                    ConnectionModel.provider_id == AUTHORIZATION_INTEGRATION_ID,
                )
                .values(last_checked_at=utc_now_aware() - timedelta(minutes=1))
            )
            await session.commit()
        await service.configure_authorization(
            tenant_id=owned_tenant, refresh_token="replacement-refresh", user_id="other-admin"
        )
    finally:
        release.set()
    with pytest.raises(SlackProvisioningConflictError, match="replaced by another setup request"):
        await stale
    state, _ciphertext = await _stored_authorization()
    assert (state.access_token, state.refresh_token) == ("opaque-access-secret-3", "opaque-refresh-secret-3")
    assert rotations == 3


@pytest.mark.parametrize("slash", [False, True], ids=["mention-only", "slash-and-mention"])
async def test_mention_provisioning_uses_saved_credentials_then_applies_changed_invocation(
    owned_tenant, slash, monkeypatch
):
    bot_id = await create_bot()
    bot_service = SlackIntegrationService(bot_id=bot_id)
    async with get_async_session() as session:
        agent_id = (await session.get(SlackBot, bot_id)).agent_id
    await bot_service.save_bot(
        tenant_id=owned_tenant,
        agent_id=agent_id,
        name="Design assistant",
        commands=["/design"] if slash else [],
        bot_scopes=["commands", "chat:write", "app_mentions:read"]
        + (["channels:history", "groups:history", "im:history", "mpim:history"] if slash else []),
        is_active=True,
        updated_by_user_id="verified-admin",
    )
    methods = Counter()
    updates = []
    created_app_id = f"A{bot_id.hex.upper()}"

    async def slack(request):
        method = request.url.path.split("/")[-1]
        methods[method] += 1
        if method == "tooling.tokens.rotate":
            return httpx.Response(200, json=rotation_response())
        body = dict(parse_qsl(request.content.decode(), strict_parsing=True))
        assert isinstance(body["manifest"], str)
        manifest = json.loads(body["manifest"])
        assert manifest["features"]["bot_user"]["display_name"] == "Analyst Agent"
        if method == "apps.manifest.create":
            assert "slash_commands" not in manifest["features"]
            assert "event_subscriptions" not in manifest["settings"]
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "app_id": created_app_id,
                    "credentials": {
                        "client_id": f"client-{bot_id}",
                        "client_secret": "client-secret",
                        "signing_secret": "signed-secret",
                    },
                },
            )
        if method == "apps.manifest.update":
            credentials = await _slack_callback_read(bot_service.get_app_credentials(tenant_id=owned_tenant))
            assert credentials.signing_secret == "signed-secret"
            assert body["app_id"] == created_app_id
            updates.append(manifest)
        return httpx.Response(200, json={"ok": True})

    service = SlackAppProvisioningService(transport=httpx.MockTransport(slack))
    await service.configure_authorization(
        tenant_id=owned_tenant, refresh_token="bootstrap-refresh", user_id="verified-admin"
    )
    args = {**provision_args(owned_tenant, bot_id), "bot_username": "design-assistant"}
    if not slash:
        record_state = service._record_state

        async def save_then_edit(tenant_id, selected_bot, user_id, state, credentials=None):
            await record_state(tenant_id, selected_bot, user_id, state, credentials)
            if state.stage == "created":
                # Interleave a real profile edit at the durable-created transaction boundary.
                await bot_service.save_bot(
                    tenant_id=owned_tenant,
                    agent_id=agent_id,
                    name="Updated design assistant",
                    commands=[],
                    bot_scopes=["chat:write", "app_mentions:read"],
                    is_active=True,
                    updated_by_user_id="other-admin",
                )

        monkeypatch.setattr(service, "_record_state", save_then_edit)
        with pytest.raises(SlackProvisioningConflictError, match="settings changed during setup"):
            await service.provision_bot(**args)
        assert methods["apps.manifest.create"] == 1
        assert methods["apps.manifest.update"] == 0
        monkeypatch.setattr(service, "_record_state", record_state)
    result = await service.provision_bot(**args)
    assert result.app_id == created_app_id
    assert updates[0]["settings"]["event_subscriptions"] == {
        "request_url": args["event_request_url"],
        "bot_events": ["app_mention", "message.channels", "message.groups", "message.im", "message.mpim"]
        if slash
        else ["app_mention"],
    }
    assert ("slash_commands" in updates[0]["features"]) is slash
    assert ("commands" in updates[0]["oauth_config"]["scopes"]["bot"]) is slash
    assert "app_mentions:read" in updates[0]["oauth_config"]["scopes"]["bot"]
    with pytest.raises(ValueError, match="username cannot be changed"):
        await service.provision_bot(**{**args, "bot_username": "different"})

    # Saving the local profile does not silently change the remote app. Apply is explicit.
    await bot_service.save_bot(
        tenant_id=owned_tenant,
        agent_id=agent_id,
        name="Design assistant",
        commands=["/design"],
        bot_scopes=["chat:write"],
        is_active=True,
        updated_by_user_id="verified-admin",
    )
    assert len(updates) == 1
    pending = (await bot_service.get_app_settings(tenant_id=owned_tenant)).provisioning
    assert (pending.stage, pending.bot_username, pending.app_id) == ("created", "design-assistant", created_app_id)
    await service.provision_bot(**args)
    assert updates[1]["oauth_config"]["scopes"]["bot"] == ["chat:write", "commands"]
    assert "event_subscriptions" not in updates[1]["settings"]
    assert [command["command"] for command in updates[1]["features"]["slash_commands"]] == ["/design"]
    assert methods == Counter(
        {"tooling.tokens.rotate": 1, "apps.manifest.validate": 1, "apps.manifest.create": 1, "apps.manifest.update": 2}
    )
    status = (await bot_service.get_app_settings(tenant_id=owned_tenant)).provisioning
    assert (status.stage, status.bot_username, status.app_id) == ("configured", "design-assistant", created_app_id)


async def test_no_invocation_or_invalid_username_is_rejected_before_slack_authority_is_used(owned_tenant):
    bot_id = await create_bot()
    async with get_async_session() as session:
        bot = await session.get(SlackBot, bot_id)
        agent_id = bot.agent_id
    bot_service = SlackIntegrationService(bot_id=bot_id)
    await bot_service.save_bot(
        tenant_id=owned_tenant,
        agent_id=agent_id,
        name="Quiet bot",
        commands=[],
        bot_scopes=["commands", "chat:write"],
        is_active=True,
        updated_by_user_id="verified-admin",
    )

    def forbidden(_request):
        raise AssertionError("Invalid invocation configuration must not use Slack authority.")

    service = SlackAppProvisioningService(transport=httpx.MockTransport(forbidden))
    with pytest.raises(ValueError, match="slash commands, mentions, or both"):
        await service.provision_bot(**provision_args(owned_tenant, bot_id))
    with pytest.raises(ValueError, match="String should match pattern"):
        await service.provision_bot(**{**provision_args(owned_tenant, bot_id), "bot_username": "Bad handle"})
    assert await service.get_bot_status(tenant_id=owned_tenant, bot_id=bot_id) is None
    assert (await bot_service.get_app_settings(tenant_id=owned_tenant)).bot_scopes == ("chat:write",)


async def test_classic_bot_scope_is_refused_before_slack_authority_is_used(owned_tenant):
    """dev-next regression: a stored ``read`` scope made apps.manifest.validate answer invalid_manifest."""
    bot_id = await create_bot()
    async with get_async_session() as session:
        bot = await session.get(SlackBot, bot_id)
        bot.bot_scopes = ["read", "commands", "chat:write", "im:write", "im:history"]
        await session.commit()

    def forbidden(_request):
        raise AssertionError("An invalid scope must not use Slack authority.")

    service = SlackAppProvisioningService(transport=httpx.MockTransport(forbidden))
    with pytest.raises(ValueError, match=r"cannot request as bot scopes, then save the bot: read\.$"):
        await service.provision_bot(**provision_args(owned_tenant, bot_id))
    assert await service.get_bot_status(tenant_id=owned_tenant, bot_id=bot_id) is None


@pytest.mark.parametrize("managed", [True, False])
async def test_bot_appearance_updates_owned_app_and_retains_confirmed_state(owned_tenant, managed):
    """A new service read must retain the icon/name, without replacing commands or credentials."""
    bot_id = await create_bot()
    rejected = False
    exported = {
        "display_information": {"name": "Research assistant"},
        "features": {"bot_user": {"display_name": "Old name"}, "slash_commands": [{"command": "/research"}]},
        "oauth_config": {"scopes": {"bot": ["chat:write"]}},
    }
    icon_requests = []
    manifests = []

    async def slack(request):
        method = request.url.path.split("/")[-1]
        if method == "tooling.tokens.rotate":
            return httpx.Response(200, json=rotation_response())
        assert request.headers["Authorization"] == "Bearer opaque-access-secret-1"
        if method == "apps.icon.set":
            assert "multipart/form-data; boundary=" in request.headers["content-type"]
            assert b'name="app_id"\r\n\r\nA12345' in request.content
            assert b'filename="icon.png"' in request.content
            assert b"\x89PNG\r\n\x1a\n" in request.content
            icon_requests.append(request.content)
            return httpx.Response(200, json={"ok": not rejected, **({"error": "missing_scope"} if rejected else {})})
        body = dict(parse_qsl(request.content.decode(), strict_parsing=True))
        assert body["app_id"] == "A12345"
        if method == "apps.manifest.export":
            return httpx.Response(200, json={"ok": True, "manifest": exported})
        assert method == "apps.manifest.update"
        manifests.append(json.loads(body["manifest"]))
        return httpx.Response(200, json={"ok": True})

    service = SlackAppProvisioningService(transport=httpx.MockTransport(slack))
    assert (await service.get_bot_appearance(tenant_id=owned_tenant, bot_id=bot_id)).display_name == "Analyst Agent"
    await set_agent_display_name_override("AnalystAgent", "Tenant Research", updated_by="admin")
    assert (await service.get_bot_appearance(tenant_id=owned_tenant, bot_id=bot_id)).display_name == "Tenant Research"
    # Save a draft override without Slack authorization; creation will consume it.
    await service.set_bot_display_name(
        tenant_id=owned_tenant, bot_id=bot_id, user_id="admin", display_name="Pic Studio"
    )
    await service.configure_authorization(tenant_id=owned_tenant, refresh_token="refresh", user_id="admin")
    async with get_async_session() as session:
        bot = await session.get(SlackBot, bot_id)
        if managed:
            bot.credentials_metadata = {
                **bot.credentials_metadata,
                "provisioning": {
                    "stage": "configured",
                    "app_id": "A12345",
                    "bot_username": "research",
                },
            }
        else:
            session.add(
                SlackInstallation(
                    bot_id=bot_id, slack_team_id="T12345", app_id="A12345", encrypted_bot_token="ciphertext"
                )
            )
        await session.commit()
    result = await service.set_bot_display_name(
        tenant_id=owned_tenant, bot_id=bot_id, user_id="admin", display_name="Pic Creative"
    )
    assert result.display_name == "Pic Creative"
    assert manifests == [
        {
            **exported,
            "features": {
                **exported["features"],
                "bot_user": {"display_name": "Pic Creative"},
            },
        }
    ]
    image = BytesIO()
    Image.new("RGB", (512, 512), "green").save(image, "PNG")
    result = await service.set_bot_icon(
        tenant_id=owned_tenant, bot_id=bot_id, user_id="admin", content=image.getvalue()
    )
    assert result.image_data_url.startswith("data:image/png;base64,")
    rejected = True
    with pytest.raises(SlackProvisioningError, match="missing_scope"):
        await service.set_bot_icon(tenant_id=owned_tenant, bot_id=bot_id, user_id="admin", content=image.getvalue())
    reloaded = await SlackAppProvisioningService().get_bot_appearance(tenant_id=owned_tenant, bot_id=bot_id)
    assert reloaded == result
    assert len(icon_requests) == 2
    async with get_async_session() as session:
        bot = await session.get(SlackBot, bot_id)
        assert bot.commands == ["/research", "/summarize"]
        assert bot.bot_scopes == ["commands", "chat:write"]
        assert bot.encrypted_credentials == {}


async def test_bot_selector_uses_public_names_without_exposing_credentials(owned_tenant):
    from types import SimpleNamespace

    from agentflow_core.app.endpoints.slack_admin import list_slack_bots

    bot_id = await create_bot()
    second_id = uuid.uuid4()
    async with get_async_session() as session:
        bot = await session.get(SlackBot, bot_id)
        bot.name = "Default Slack Bot"
        session.add(
            SlackBot(
                id=second_id,
                agent_id=bot.agent_id,
                name="Internal binding",
                commands=[],
                bot_scopes=[],
                encrypted_credentials={"bot_token": "must-not-be-exposed"},
                credentials_metadata={"bot_display_name": "Pic Studio"},
                is_active=True,
            )
        )
        await session.commit()
    await set_agent_display_name_override("AnalystAgent", "Tenant Research", updated_by="admin")
    response = await list_slack_bots(current_user=SimpleNamespace(tenant_name=owned_tenant))
    profiles = {row.id: row.model_dump(mode="json") for row in response}
    assert profiles[bot_id]["name"] == "Default Slack Bot"
    assert profiles[bot_id]["display_name"] == "Tenant Research"
    assert profiles[second_id]["display_name"] == "Pic Studio"
    assert profiles[second_id]["bot_scopes"] == []
    assert all("credentials" not in key for row in profiles.values() for key in row)


@pytest.mark.parametrize("scopes", [[], ["chat:write", "users:read"]])
async def test_bot_updates_preserve_permissions_and_persist_enabled_state(owned_tenant, scopes):
    from agentflow_core.app.endpoints.slack_admin import SlackBotUpdateRequest, list_slack_bots, update_slack_bot
    from tests.fixtures.principals import authenticated_principal_fixture

    bot_id = await create_bot()
    async with get_async_session() as session:
        bot = await session.get(SlackBot, bot_id)
        bot.commands = []
        bot.bot_scopes = scopes
        bot.credentials_metadata = {"bot_display_name": "Support assistant"}
        agent_id = bot.agent_id
        await session.commit()
    principal = authenticated_principal_fixture(user_id="admin", tenant_name=owned_tenant)
    for active in (True, False, True):
        body = SlackBotUpdateRequest(
            agent_id=agent_id,
            name="Research assistant",
            commands=[],
            bot_scopes=scopes,
            is_active=active,
        )
        result = await update_slack_bot(bot_id, body, current_user=principal)
        assert result.bot_scopes == scopes
        assert result.is_active is active
        # A fresh read must retain the setting without adding permissions or changing credentials.
        reloaded = next(bot for bot in await list_slack_bots(current_user=principal) if bot.id == bot_id)
        assert reloaded.bot_scopes == scopes
        assert reloaded.is_active is active
        assert reloaded.display_name == "Support assistant"
        async with get_async_session() as session:
            saved = await session.get(SlackBot, bot_id)
            assert saved.commands == []
            assert saved.encrypted_credentials == {}
            assert saved.credentials_metadata == {"bot_display_name": "Support assistant"}
