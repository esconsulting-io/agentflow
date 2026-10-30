"""Different agent bots can share a Slack workspace without sharing credentials or state."""

import uuid

import pytest

from framework.database.connection import get_async_session
from framework.database.migration_models import Agent, Conversation
from framework.services.slack_integration_service import SlackInstallationDisabledError, SlackIntegrationService
from framework.utils.encryption import get_encryption_service

pytestmark = [pytest.mark.integration, pytest.mark.database]


async def test_workspace_credentials_receipts_and_threads_are_isolated_per_bot(processing_tenant, monkeypatch):
    monkeypatch.setenv("ENCRYPTION_KEY", "0" * 64)
    get_encryption_service.cache_clear()
    agent_ids = [str(uuid.uuid4()), str(uuid.uuid4())]
    conversation_ids = [str(uuid.uuid4()), str(uuid.uuid4())]
    bots = [SlackIntegrationService(bot_id=uuid.uuid4()) for _ in agent_ids]
    try:
        async with get_async_session() as session:
            session.add_all([Agent(id=id, name=f"Agent {index}") for index, id in enumerate(agent_ids)])
            await session.commit()
            session.add_all(
                [
                    Conversation(id=id, agent_id=agent_id, owner_user_id="slack-owner")
                    for id, agent_id in zip(conversation_ids, agent_ids, strict=True)
                ]
            )
            await session.commit()
        for index, (service, agent_id) in enumerate(zip(bots, agent_ids, strict=True)):
            await service.save_bot(
                tenant_id=processing_tenant,
                agent_id=agent_id,
                name=f"Bot {index}",
                commands=[f"/bot{index}"],
                bot_scopes=["commands", "chat:write"],
                is_active=True,
                updated_by_user_id="slack-owner",
            )
            await service.save_app_settings(
                tenant_id=processing_tenant,
                updated_by_user_id="slack-owner",
                client_id=f"client-{index}",
                client_secret=f"client-secret-{index}",
                signing_secret=f"signing-secret-{index}",
            )
            await service.save_installation(
                tenant_id=processing_tenant,
                slack_team_id="T12345",
                bot_token=f"xoxb-bot-{index}",
                app_id=f"A1234{index}",
                installed_by_user_id="slack-owner",
            )
            _, claimed = await service.record_event_receipt(
                tenant_id=processing_tenant, slack_team_id="T12345", slack_event_id="Ev12345"
            )
            assert claimed is True
            await service.create_thread_binding(
                tenant_id=processing_tenant,
                slack_team_id="T12345",
                slack_channel_id="C12345",
                slack_thread_ts="1700000000.000001",
                conversation_id=conversation_ids[index],
            )
        for index, service in enumerate(bots):
            credentials = await service.get_app_credentials(tenant_id=processing_tenant)
            assert credentials.signing_secret == f"signing-secret-{index}"
            tokens = await service.get_installation_tokens(tenant_id=processing_tenant, slack_team_id="T12345")
            assert tokens.bot_token == f"xoxb-bot-{index}"
            _, claimed = await service.record_event_receipt(
                tenant_id=processing_tenant, slack_team_id="T12345", slack_event_id="Ev12345"
            )
            assert claimed is False
            binding = await service.get_thread_binding(
                tenant_id=processing_tenant,
                slack_team_id="T12345",
                slack_channel_id="C12345",
                slack_thread_ts="1700000000.000001",
            )
            assert binding.conversation_id == conversation_ids[index]
        with pytest.raises(ValueError, match="already belongs to another bot"):
            await bots[1].save_app_settings(
                tenant_id=processing_tenant,
                updated_by_user_id="slack-owner",
                client_id="client-0",
            )
        assert (await bots[1].get_app_credentials(tenant_id=processing_tenant)).client_id == "client-1"
        await bots[0].save_bot(
            tenant_id=processing_tenant,
            agent_id=agent_ids[0],
            name="Disabled bot",
            commands=[],
            bot_scopes=["commands"],
            is_active=False,
            updated_by_user_id="slack-owner",
        )
        with pytest.raises(SlackInstallationDisabledError, match="Slack bot is disabled"):
            await bots[0].get_installation_tokens(tenant_id=processing_tenant, slack_team_id="T12345")
        assert (
            await bots[1].get_installation_tokens(tenant_id=processing_tenant, slack_team_id="T12345")
        ).bot_token == "xoxb-bot-1"
    finally:
        get_encryption_service.cache_clear()


async def test_file_delivery_resumes_saved_upload_without_regenerating_and_rejects_relinked_user(
    processing_tenant, monkeypatch
):
    from unittest.mock import AsyncMock

    import httpx
    import sqlalchemy as sa

    from config.settings import settings
    from framework.database.migration_models import Attachment, PersistenceOutbox
    from framework.services.outbox_service import TerminalOutboxError
    from framework.slack import file_delivery
    from framework.slack.principal import linked_user_principal_id

    monkeypatch.setenv("ENCRYPTION_KEY", "0" * 64)
    monkeypatch.setattr(settings, "AUTH0_ISSUER", "https://tenant.auth0.test")
    get_encryption_service.cache_clear()
    bot = SlackIntegrationService(bot_id=uuid.uuid4())
    agent_id, conversation_id, file_id = (str(uuid.uuid4()) for _ in range(3))
    async with get_async_session() as session:
        session.add(Agent(id=agent_id, name="Output agent"))
        await session.commit()
        session.add(
            Conversation(id=conversation_id, agent_id=agent_id, owner_user_id=linked_user_principal_id("auth0|author"))
        )
        await session.commit()
        session.add(
            Attachment(
                id=file_id,
                conversation_id=conversation_id,
                filename="image.png",
                file_type="png",
                file_size=3,
                file_path="",
                extra_metadata={"s3_key": "test-only"},
            )
        )
        await session.commit()
    await bot.save_bot(
        tenant_id=processing_tenant,
        agent_id=agent_id,
        name="Output bot",
        commands=["/output"],
        bot_scopes=["files:write", "files:read"],
        is_active=True,
        updated_by_user_id="test-admin",
    )
    await bot.save_installation(
        tenant_id=processing_tenant,
        slack_team_id="TOUTPUT",
        bot_token="xoxb-test-only",
        app_id="AOUTPUT",
        installed_by_user_id="test-admin",
    )
    await bot.upsert_user_link(
        tenant_id=processing_tenant,
        slack_team_id="TOUTPUT",
        slack_user_id="UAUTHOR",
        auth0_user_id="auth0|author",
        email="author@example.test",
    )
    shares = {}
    complete_calls = []

    class Slack:
        async def files_getUploadURLExternal(self, **kwargs):
            assert kwargs == {"filename": "image.png", "length": 3}
            return {"upload_url": "https://files.slack.com/upload/test", "file_id": "FSAVED"}

        async def files_info(self, *, file):
            assert file == "FSAVED"
            return {"file": {"shares": shares}}

        async def files_completeUploadExternal(self, **kwargs):
            complete_calls.append(kwargs)
            shares["public"] = {"COUTPUT": [{"thread_ts": None}]}
            # Slack accepted the share, but the connection lost its response.
            raise TimeoutError("response lost")

    monkeypatch.setattr(file_delivery, "AsyncWebClient", lambda **_kwargs: Slack())
    monkeypatch.setattr(file_delivery, "fetch_attachment_bytes", AsyncMock(return_value=b"png"))
    real_http = httpx.AsyncClient
    monkeypatch.setattr(
        file_delivery.httpx,
        "AsyncClient",
        lambda **kwargs: real_http(**kwargs, transport=httpx.MockTransport(lambda _request: httpx.Response(200))),
    )
    delivery = file_delivery.SlackFileDelivery(
        tenant_id=processing_tenant,
        bot_id=bot.bot_id,
        team_id="TOUTPUT",
        channel_id="COUTPUT",
        thread_ts=None,
        user_id="UAUTHOR",
        principal_user_id=linked_user_principal_id("auth0|author"),
        conversation_id=conversation_id,
        file_id=file_id,
    )
    async with get_async_session() as session:
        await file_delivery.upload_file(delivery.model_dump(mode="json"), session=session)
        await session.commit()
    async with get_async_session() as session:
        saved = (
            await session.execute(
                sa.select(PersistenceOutbox.payload).where(PersistenceOutbox.handler == "slack_share_file")
            )
        ).scalar_one()
    assert saved["slack_file_id"] == "FSAVED"
    with pytest.raises(TimeoutError, match="response lost"):
        await file_delivery.share_file(saved)
    await file_delivery.share_file(saved)
    assert complete_calls == [{"files": [{"id": "FSAVED"}], "channel_id": "COUTPUT", "thread_ts": None}]
    file_delivery.fetch_attachment_bytes.assert_awaited_once()
    await bot.upsert_user_link(
        tenant_id=processing_tenant,
        slack_team_id="TOUTPUT",
        slack_user_id="UAUTHOR",
        auth0_user_id="auth0|other",
        email="other@example.test",
    )
    with pytest.raises(TerminalOutboxError, match="no longer linked"):
        await file_delivery.share_file(saved)
    get_encryption_service.cache_clear()


async def test_durable_slash_jobs_use_each_bound_agent_and_linked_human(processing_tenant, monkeypatch):
    from unittest.mock import AsyncMock

    import sqlalchemy as sa

    from app.slack_http_dispatcher import register_app_slack_turn_handler_factory
    from app.slack_runtime import AgentFlowSlackRuntimeService
    from config.settings import settings
    from framework.slack import http_dispatcher
    from framework.slack.commands import SlackCommand
    from framework.slack.jobs import SlackTurnJob, process_slack_turn_job, queue_slack_turn
    from framework.slack.principal import linked_user_principal_id

    monkeypatch.setenv("ENCRYPTION_KEY", "0" * 64)
    monkeypatch.setattr(settings, "AUTH0_ISSUER", "https://tenant.auth0.test")
    get_encryption_service.cache_clear()
    actor = linked_user_principal_id("auth0|requester")
    agents = [str(uuid.uuid4()) for _ in range(2)]
    async with get_async_session() as session:
        session.add_all([Agent(id=id, name=f"Command agent {id}") for id in agents])
        await session.commit()
    calls = []
    clients = {}

    async def chat(*, request, id, current_user, credentials):
        assert current_user.runtime_budget_context.funder_subject.subject_id == processing_tenant
        assert current_user.runtime_budget_context.guardrail_identity.user_id == actor
        calls.append((id, current_user.user_id, request.message, request.origin_metadata["slack_bot_id"]))
        return {"conversation_id": "unused-text-only", "assistant_message": "An ordinary agent reply"}

    def client(token):
        result = SimpleNamespace(
            chat_postEphemeral=AsyncMock(return_value={"ok": True}),
            chat_postMessage=AsyncMock(return_value={"ok": True, "ts": "1.2"}),
        )
        clients[token] = result
        return result

    from types import SimpleNamespace

    monkeypatch.setattr(
        "app.slack_turn_handler.AgentFlowSlackRuntimeService",
        lambda **kwargs: AgentFlowSlackRuntimeService(**kwargs, agent_chat_func=chat),
    )
    monkeypatch.setattr(http_dispatcher, "_slack_client_factory", client)
    monkeypatch.setattr(http_dispatcher, "_turn_handler_factory", None)
    register_app_slack_turn_handler_factory()
    for index, agent_id in enumerate(agents):
        service = SlackIntegrationService(bot_id=uuid.uuid4())
        await service.save_bot(
            tenant_id=processing_tenant,
            agent_id=agent_id,
            name=f"Command bot {index}",
            commands=[f"/command{index}"],
            bot_scopes=["commands", "chat:write"],
            is_active=True,
            updated_by_user_id=actor,
        )
        await service.save_installation(
            tenant_id=processing_tenant,
            slack_team_id="TCOMMAND",
            bot_token=f"xoxb-command-{index}",
            app_id=f"ACOMMAND{index}",
            installed_by_user_id=actor,
        )
        await service.upsert_user_link(
            tenant_id=processing_tenant,
            slack_team_id="TCOMMAND",
            slack_user_id="UREQUESTER",
            auth0_user_id="auth0|requester",
            email="requester@example.test",
        )
        command = SlackCommand(
            invocation_id=uuid.uuid4(),
            api_app_id=f"ACOMMAND{index}",
            team_id="TCOMMAND",
            channel_id="CCOMMAND",
            user_id="UREQUESTER",
            command=f"/command{index}",
            text=f"request {index}",
        )
        job = SlackTurnJob(
            bot_id=service.bot_id,
            kind="command",
            payload={
                **command.model_dump(mode="json"),
                "token": "retired-secret",
                "response_url": "https://hooks.slack.com/commands/test-only",
            },
        )
        job_id = await queue_slack_turn(
            tenant_id=processing_tenant, request=job, delivery_id=str(command.invocation_id)
        )
        assert (
            await queue_slack_turn(tenant_id=processing_tenant, request=job, delivery_id=str(command.invocation_id))
            == job_id
        )
        async with get_async_session() as session:
            config = (
                await session.execute(sa.text("SELECT metadata->'config' FROM batch_jobs WHERE id=:id"), {"id": job_id})
            ).scalar_one()
        assert "token" not in config["payload"]
        assert "response_url" not in config["payload"]
        await process_slack_turn_job(job_id=job_id, tenant_id=processing_tenant, request_payload=config)
        await process_slack_turn_job(job_id=job_id, tenant_id=processing_tenant, request_payload=config)
        async with get_async_session() as session:
            status = (
                await session.execute(
                    sa.text("SELECT status, created_by_user_id FROM batch_jobs WHERE id=:id"), {"id": job_id}
                )
            ).one()
        assert tuple(status) == ("completed", actor)
        assert calls[-1] == (agent_id, actor, f"request {index}", str(service.bot_id))
        clients[f"xoxb-command-{index}"].chat_postMessage.assert_awaited_once()
    assert len(calls) == 2

    # An expired execution lease must not replay an agent with potentially paid or external actions.
    from datetime import datetime, timedelta, timezone

    from framework.batch.job_store import mark_processing, recover_stale_batch_jobs

    interrupted_id = await queue_slack_turn(tenant_id=processing_tenant, request=job, delivery_id=str(uuid.uuid4()))
    assert await mark_processing(interrupted_id) is not None
    async with get_async_session() as session:
        await session.execute(
            sa.text("UPDATE batch_jobs SET lease_expires_at=:expired WHERE id=:id"),
            {"id": interrupted_id, "expired": datetime.now(timezone.utc) - timedelta(minutes=1)},
        )
        await session.commit()
    await recover_stale_batch_jobs(tenant_id=processing_tenant)
    async with get_async_session() as session:
        status = (
            await session.execute(sa.text("SELECT status FROM batch_jobs WHERE id=:id"), {"id": interrupted_id})
        ).scalar_one()
    assert status == "failed"
    await process_slack_turn_job(job_id=interrupted_id, tenant_id=processing_tenant, request_payload=config)
    assert len(calls) == 2
    get_encryption_service.cache_clear()
