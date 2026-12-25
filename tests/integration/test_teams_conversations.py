"""Teams channel replies reuse the saved chat visible to the linked owner."""

from dataclasses import replace
from datetime import datetime, timezone
from uuid import uuid4

import pytest

from agentflow_core.app.endpoints.conversations import list_all_conversations
from agentflow_core.catalog_authoring.agent_catalog_store import AgentCatalogStore
from agentflow_core.database.connection import get_database
from agentflow_core.models.agent_models import AgentConfig
from agentflow_core.teams.conversations import resolve_teams_conversation
from agentflow_core.teams.events import TeamsChannelMessage
from tests.fixtures.admin_only_agent import declare_admin_only
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id
from tests.integration.test_conversation_read_efficiency import endpoint_kwargs

pytestmark = [pytest.mark.integration, pytest.mark.database]


async def test_unmentioned_reply_uses_the_same_owned_conversation(processing_tenant):
    owner = canonical_test_user_id("teams-linked-owner")
    other_owner = canonical_test_user_id("teams-other-owner")
    agent_id = "teams-test-agent"
    await AgentCatalogStore(await get_database()).create_agent(
        AgentConfig(id=agent_id, name=agent_id, is_system_agent=False)
    )
    opening = TeamsChannelMessage(
        tenant_id=uuid4(),
        bot_account_id="28:teams-test-bot",
        team_id="teams-test-team",
        channel_id="19:teams-test-channel@thread.tacv2",
        root_message_id="100",
        activity_id="100",
        sender_id=uuid4(),
        text="Remember the teal otter",
        mentions_bot=True,
    )
    reply = replace(opening, activity_id="101", text="What did I ask you to remember?", mentions_bot=False)
    options = {"owner_user_id": owner, "agent_id": agent_id, "thread_replies_enabled": True}
    assert await resolve_teams_conversation(reply, **options) is None

    conversation = await resolve_teams_conversation(opening, **options)
    assert conversation is not None
    assert conversation.title == "Remember the teal otter"
    continued = await resolve_teams_conversation(reply, **options)
    assert continued is not None
    assert continued.id == conversation.id
    shared = await resolve_teams_conversation(reply, **{**options, "owner_user_id": other_owner})
    assert shared is not None and shared.id == conversation.id
    assert await resolve_teams_conversation(reply, **{**options, "thread_replies_enabled": False}) is None

    principal = authenticated_principal_fixture(user_id=owner, tenant_name=processing_tenant)
    listed = await list_all_conversations(
        **endpoint_kwargs(
            list_all_conversations, current_user=principal, origin_type="user_chat,slack_thread,teams_thread"
        )
    )
    assert [(row.id, row.origin_type) for row in listed.conversations] == [(conversation.id, "teams_thread")]


@pytest.mark.parametrize("linked", [True, False], ids=["linked", "unlinked"])
async def test_durable_teams_reply_keeps_history_and_deduplicates_delivery(funded_agent_runtime, monkeypatch, linked):
    import secrets

    import sqlalchemy as sa

    from agentflow_core.agent_catalog.shared_registry import set_agent_registry
    from agentflow_core.app.job_runtimes import register_app_job_runtimes
    from agentflow_core.bootstrap.database_registry import DatabaseBackedRegistry
    from agentflow_core.database.migration_models import BatchJob, TeamsBot
    from agentflow_core.teams.identity import teams_bot_identity, teams_member_identity
    from agentflow_core.teams.jobs import TeamsTurnJob, process_teams_turn_job, queue_teams_turn
    from agentflow_core.teams.models import TeamsBotSettings
    from agentflow_core.teams.service import enroll_current_user, save_bot
    from agentflow_core.utils.encryption import get_encryption_service

    state = funded_agent_runtime
    set_agent_registry(DatabaseBackedRegistry(cache_enabled=False))
    register_app_job_runtimes()
    state.replies.extend(["I will remember the teal otter.", "You asked me to remember the teal otter."])
    monkeypatch.setenv("ENCRYPTION_KEY", secrets.token_hex(32))
    get_encryption_service.cache_clear()
    tenant_id, client_id, sender_id = uuid4(), uuid4(), uuid4()
    bot_id = await save_bot(
        TeamsBotSettings(
            agent_id=state.agent_id,
            name="Test agent",
            microsoft_tenant_id=tenant_id,
            client_id=client_id,
            client_secret="disposable-test-secret",
        )
    )
    if linked:
        await enroll_current_user(bot_id=bot_id, principal_id=state.owner, email="teams-owner@example.test")
    sender_principal = state.owner if linked else teams_member_identity(tenant_id, sender_id).user_id
    delivered = []

    class Connector:
        def __init__(self, _bot, _service_url):
            pass

        async def member(self, _conversation_id, _user_id):
            return {
                "aadObjectId": str(sender_id),
                "tenantId": str(tenant_id),
                "userRole": "user",
                "email": "teams-owner@example.test",
            }

        async def send(self, conversation_id, root_message_id, text):
            delivered.append((conversation_id, root_message_id, text))
            return str(len(delivered))

    monkeypatch.setattr("agentflow_core.teams.jobs.TeamsConnector", Connector)
    channel_id = "19:qa-channel@thread.tacv2"
    activity = {
        "type": "message",
        "channelId": "msteams",
        "id": "100",
        "recipient": {"id": f"28:{client_id}"},
        "from": {"id": "29:linked-owner", "aadObjectId": str(sender_id)},
        "channelData": {"tenant": {"id": str(tenant_id)}, "team": {"id": "qa-team"}, "channel": {"id": channel_id}},
        "conversation": {"id": f"{channel_id};messageid=100"},
        "serviceUrl": "https://smba.trafficmanager.net/amer/",
        "text": "<at>Test agent</at> Remember the teal otter.",
        "entities": [{"type": "mention", "mentioned": {"id": f"28:{client_id}"}, "text": "<at>Test agent</at>"}],
    }
    try:
        first = TeamsTurnJob(bot_id=bot_id, activity=activity)
        first_id = await queue_teams_turn(tenant_id=state.tenant, request=first)
        assert first_id is not None
        reply = TeamsTurnJob(
            bot_id=bot_id,
            activity={
                **activity,
                "id": "101",
                "replyToId": "100",
                "text": "What did I ask you to remember?",
                "entities": [],
            },
        )
        reply_id = await queue_teams_turn(tenant_id=state.tenant, request=reply)
        assert reply_id is not None
        await process_teams_turn_job(
            job_id=reply_id,
            tenant_id=state.tenant,
            request_payload=reply.model_dump(mode="json"),
        )
        assert delivered == []
        await process_teams_turn_job(
            job_id=first_id,
            tenant_id=state.tenant,
            request_payload=first.model_dump(mode="json"),
        )
        duplicate_id = await queue_teams_turn(tenant_id=state.tenant, request=first)
        assert duplicate_id == first_id
        await process_teams_turn_job(
            job_id=duplicate_id,
            tenant_id=state.tenant,
            request_payload=first.model_dump(mode="json"),
        )
        assert len(delivered) == 1
        # Database and worker clocks may differ slightly; make the deferred job unambiguously due.
        async with (await get_database()).async_session_factory() as session:
            await session.execute(
                sa.update(BatchJob)
                .where(BatchJob.id == reply_id)
                .values(run_after=datetime(2000, 1, 1, tzinfo=timezone.utc))
            )
            await session.commit()
        await process_teams_turn_job(
            job_id=reply_id,
            tenant_id=state.tenant,
            request_payload=reply.model_dump(mode="json"),
        )
        assert delivered == [
            (activity["conversation"]["id"], "100", "I will remember the teal otter."),
            (activity["conversation"]["id"], "100", "You asked me to remember the teal otter."),
        ]
        assert "previous_response_id" not in state.provider_calls[1]
        principal = authenticated_principal_fixture(user_id=sender_principal, tenant_name=state.tenant)
        listed = await list_all_conversations(
            **endpoint_kwargs(list_all_conversations, current_user=principal, origin_type="teams_thread")
        )
        assert len(listed.conversations) == 1
        chat = listed.conversations[0]
        assert chat.title == "Remember the teal otter."
        from agentflow_core.conversation_management.conversation_service import ConversationService

        parts, _ = await ConversationService.list_conversation_message_parts(chat.id)
        assert [(part.part_type, part.content) for part in parts] == [
            ("user", "Remember the teal otter."),
            ("agent_text", "I will remember the teal otter."),
            ("user", "What did I ask you to remember?"),
            ("agent_text", "You asked me to remember the teal otter."),
        ]
        async with (await get_database()).async_session_factory() as session:
            usage = (
                await session.execute(
                    sa.text(
                        "SELECT DISTINCT user_id, principal_type FROM llm_usage_events WHERE conversation_id = :id"
                    ),
                    {"id": chat.id},
                )
            ).all()
            assert usage == [(teams_bot_identity(state.tenant, bot_id).user_id, "service")]
            statuses = (
                await session.execute(
                    sa.select(BatchJob.id, BatchJob.status).where(BatchJob.id.in_([first_id, reply_id]))
                )
            ).all()
        assert dict(statuses) == {first_id: "completed", reply_id: "completed"}
    finally:
        async with (await get_database()).async_session_factory() as session:
            await session.execute(sa.delete(TeamsBot).where(TeamsBot.id == bot_id))
            await session.commit()
        set_agent_registry(None)
        get_encryption_service.cache_clear()


async def test_authenticated_callback_queues_once_and_ignores_unrelated_messages(processing_tenant, monkeypatch):
    from datetime import datetime, timedelta, timezone
    import secrets
    from types import SimpleNamespace

    from cryptography.hazmat.primitives.asymmetric import rsa
    from fastapi import FastAPI
    import httpx
    import jwt
    import sqlalchemy as sa

    from agentflow_core.app.endpoints.teams import router
    from agentflow_core.database.migration_models import BatchJob
    from agentflow_core.teams.client import bot_framework_jwks
    from agentflow_core.teams.models import TeamsBotSettings
    from agentflow_core.teams.service import save_bot
    from agentflow_core.utils.encryption import get_encryption_service

    monkeypatch.setenv("ENCRYPTION_KEY", secrets.token_hex(32))
    get_encryption_service.cache_clear()
    agent_id = "teams-auth-test-agent"
    await AgentCatalogStore(await get_database()).create_agent(
        AgentConfig(id=agent_id, name=agent_id, is_system_agent=False)
    )
    tenant_id, app_id = uuid4(), uuid4()
    bot_id = await save_bot(
        TeamsBotSettings(
            agent_id=agent_id,
            name="QA",
            microsoft_tenant_id=tenant_id,
            client_id=app_id,
            client_secret="disposable-test-secret",
        )
    )
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)

    async def _signing_key(_token):
        return SimpleNamespace(key=key.public_key())

    monkeypatch.setattr(bot_framework_jwks, "signing_key", _signing_key)
    url = "https://smba.trafficmanager.net/amer/"
    claims = {
        "iss": "https://api.botframework.com",
        "aud": str(app_id),
        "serviceurl": url,
        "iat": datetime.now(timezone.utc),
        "exp": datetime.now(timezone.utc) + timedelta(minutes=5),
    }
    authorization = {"Authorization": f"Bearer {jwt.encode(claims, key, algorithm='RS256')}"}
    channel = "19:test-channel@thread.tacv2"
    payload = {
        "type": "message",
        "channelId": "msteams",
        "id": "100",
        "serviceUrl": url,
        "recipient": {"id": f"28:{app_id}"},
        "from": {"id": "29:member", "aadObjectId": str(uuid4())},
        "conversation": {"id": f"{channel};messageid=100"},
        "channelData": {"tenant": {"id": str(tenant_id)}, "team": {"id": "team"}, "channel": {"id": channel}},
        "text": "<at>QA</at> Hello",
        "entities": [{"type": "mention", "mentioned": {"id": f"28:{app_id}"}, "text": "<at>QA</at>"}],
    }
    app = FastAPI()
    app.include_router(router, prefix="/api/v1")
    path = f"/api/v1/teams/tenants/{processing_tenant}/bots/{bot_id}/messages"
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="https://agent.example"
        ) as client:
            assert (await client.post(path, json=payload)).status_code == 401
            unrelated = {**payload, "text": "Team discussion", "entities": []}
            assert (await client.post(path, json=unrelated, headers=authorization)).status_code == 202
            wrong_tenant = {**payload, "channelData": {**payload["channelData"], "tenant": {"id": str(uuid4())}}}
            assert (await client.post(path, json=wrong_tenant, headers=authorization)).status_code == 403
            for _ in range(2):
                response = await client.post(path, json=payload, headers=authorization)
                assert response.status_code == 202, response.text
        async with (await get_database()).async_session_factory() as session:
            jobs = (
                await session.scalars(
                    sa.select(BatchJob).where(BatchJob.job_metadata["operation"].astext == "teams_turn")
                )
            ).all()
        assert len(jobs) == 1
        assert jobs[0].job_metadata["config"]["activity"]["text"] == payload["text"]
    finally:
        get_encryption_service.cache_clear()


async def test_account_enrollment_respects_agent_access_and_admin_identity_mapping(processing_tenant, monkeypatch):
    import secrets

    from fastapi import HTTPException
    import sqlalchemy as sa

    from agentflow_core.app.endpoints.teams import connect_account
    from agentflow_core.bundled.agents.eval_improver_agent import EvalImproverAgent
    from agentflow_core.context.tool_context import get_auth_principal, set_auth_principal
    from agentflow_core.database.migration_models import TeamsUserLink
    from agentflow_core.domain_errors import DomainOperationError
    from agentflow_core.teams.models import TeamsAccountConnection, TeamsBotSettings
    from agentflow_core.teams.service import enroll_current_user, save_bot
    from agentflow_core.utils.encryption import get_encryption_service

    monkeypatch.setenv("ENCRYPTION_KEY", secrets.token_hex(32))
    get_encryption_service.cache_clear()
    declare_admin_only(monkeypatch, EvalImproverAgent)
    db = await get_database()
    agent_id = "teams-restricted-agent"
    await AgentCatalogStore(db).create_agent(
        AgentConfig(id=agent_id, name=EvalImproverAgent.__name__, is_system_agent=False)
    )
    bot_id = await save_bot(
        TeamsBotSettings(
            agent_id=agent_id,
            name="Restricted",
            microsoft_tenant_id=uuid4(),
            client_id=uuid4(),
            client_secret="disposable-test-secret",
        )
    )
    principal = authenticated_principal_fixture(
        user_id="teams-non-admin",
        tenant_name=processing_tenant,
        email="member@example.test",
        token_claims={"email_verified": True},
    )
    previous = get_auth_principal()
    set_auth_principal(principal)
    try:
        with pytest.raises(DomainOperationError) as restricted:
            await enroll_current_user(bot_id=bot_id, principal_id=principal.user_id, email="member@example.test")
        assert restricted.value.reason == "access_denied"
        with pytest.raises(HTTPException) as normal_account:
            await connect_account(
                bot_id=bot_id, payload=TeamsAccountConnection(), credentials=None, current_user=principal
            )
        assert (normal_account.value.status_code, normal_account.value.detail) == (
            403,
            "Tenant admin permission required for this agent.",
        )
        with pytest.raises(HTTPException) as mapping:
            await connect_account(
                bot_id=bot_id,
                payload=TeamsAccountConnection(teams_email="other@example.test"),
                credentials=None,
                current_user=principal,
            )
        assert mapping.value.status_code == 403
        async with db.async_session_factory() as session:
            assert await session.scalar(sa.select(sa.func.count()).select_from(TeamsUserLink)) == 0
    finally:
        set_auth_principal(previous)
        get_encryption_service.cache_clear()


async def test_teams_settings_domain_refusals_keep_http_status_and_saved_identity(processing_tenant, monkeypatch):
    import secrets

    from fastapi import HTTPException
    import sqlalchemy as sa

    from agentflow_core.app.teams_operations import get_bot, save_bot
    from agentflow_core.database.migration_models import TeamsBot
    from agentflow_core.teams.models import TeamsBotSettings
    from agentflow_core.utils.encryption import get_encryption_service

    monkeypatch.setenv("ENCRYPTION_KEY", secrets.token_hex(32))
    get_encryption_service.cache_clear()
    db = await get_database()
    agent_id = "teams-domain-settings"
    settings = TeamsBotSettings(agent_id=agent_id, name="Domain QA", microsoft_tenant_id=uuid4(), client_id=uuid4())
    try:
        with pytest.raises(HTTPException) as missing:
            await save_bot(settings)
        assert (missing.value.status_code, missing.value.detail) == (404, "Agent not found")
        await AgentCatalogStore(db).create_agent(AgentConfig(id=agent_id, name=agent_id, is_system_agent=False))
        with pytest.raises(HTTPException) as absent_secret:
            await save_bot(settings)
        assert (absent_secret.value.status_code, absent_secret.value.detail) == (
            422,
            "A client secret is required for the first connection.",
        )
        with pytest.raises(HTTPException) as blank_secret:
            await save_bot(TeamsBotSettings(**{**settings.model_dump(), "client_secret": " "}))
        assert (blank_secret.value.status_code, blank_secret.value.detail) == (
            422,
            "The client secret cannot be blank.",
        )
        bot_id = await save_bot(
            TeamsBotSettings(**{**settings.model_dump(), "client_secret": "synthetic-test-only-secret"})
        )
        original = await get_bot(bot_id)
        with pytest.raises(HTTPException) as conflict:
            await save_bot(TeamsBotSettings(**{**settings.model_dump(), "client_id": uuid4()}))
        assert (conflict.value.status_code, conflict.value.detail) == (
            409,
            "Disable and remove the existing Teams connection before changing its identity.",
        )
        saved = await get_bot(bot_id)
        assert (saved.id, saved.client_id, saved.encrypted_client_secret) == (
            original.id,
            original.client_id,
            original.encrypted_client_secret,
        )
        async with db.async_session_factory() as session, session.begin():
            await session.execute(sa.update(TeamsBot).where(TeamsBot.id == bot_id).values(enabled=False))
        with pytest.raises(HTTPException) as disabled:
            await get_bot(bot_id)
        assert (disabled.value.status_code, disabled.value.detail) == (404, "Teams bot connection is unavailable")
    finally:
        get_encryption_service.cache_clear()
