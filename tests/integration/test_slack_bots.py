"""Bot credentials stay isolated while workspace user links remain shared."""

import uuid

import pytest
from sqlalchemy import func
from sqlalchemy.exc import IntegrityError

from agentflow_core.database._sqlstate import PG_FOREIGN_KEY_VIOLATION, sqlstate
from agentflow_core.database.connection import get_async_session
from agentflow_core.database.migration_models import Agent, Conversation
from agentflow_core.slack.slack_integration_service import (
    SlackAppNotConfiguredError,
    SlackInstallationDisabledError,
    SlackIntegrationService,
)
from agentflow_core.utils.encryption import get_encryption_service
from tests.fixtures.principals import canonical_test_user_id

pytestmark = [pytest.mark.integration, pytest.mark.database]


async def test_workspace_credentials_receipts_and_threads_are_isolated_per_bot(processing_tenant, monkeypatch):
    monkeypatch.setenv("ENCRYPTION_KEY", "0" * 64)
    get_encryption_service.cache_clear()
    agent_ids = [str(uuid.uuid4()), str(uuid.uuid4())]
    conversation_ids = [str(uuid.uuid4()), str(uuid.uuid4())]
    bots = [SlackIntegrationService(bot_id=uuid.uuid4()) for _ in agent_ids]
    try:
        # Fresh tenants have no implicit bot: OAuth must fail clearly before inserting a state with a missing FK.
        with pytest.raises(SlackAppNotConfiguredError, match="Slack bot not found"):
            await bots[0].create_oauth_state(tenant_id=processing_tenant, admin_user_id="slack-owner")
        # A missing bot is a storage failure, not a redelivery of an existing event.
        with pytest.raises(IntegrityError) as missing_bot:
            await bots[0].record_event_receipt(
                tenant_id=processing_tenant, slack_team_id="T12345", slack_event_id="Ev12345"
            )
        assert sqlstate(missing_bot.value) == PG_FOREIGN_KEY_VIOLATION
        async with get_async_session() as session:
            session.add_all([Agent(id=id, name=f"Agent {index}") for index, id in enumerate(agent_ids)])
            await session.commit()
            session.add_all(
                [
                    Conversation(id=id, origin_type="user_chat", agent_id=agent_id, owner_user_id="slack-owner")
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
            app_settings = await service.get_app_settings(tenant_id=processing_tenant)
            assert app_settings.agent_id == agent_ids[index]
            assert app_settings.bot_scopes == ("commands", "chat:write")
            assert app_settings.is_active is True
            credentials = await service.get_app_credentials(tenant_id=processing_tenant)
            assert credentials.signing_secret == f"signing-secret-{index}"
            tokens = await service.get_installation_tokens(tenant_id=processing_tenant, slack_team_id="T12345")
            assert tokens.bot_token == f"xoxb-bot-{index}"
            _, claimed = await service.record_event_receipt(
                tenant_id=processing_tenant, slack_team_id="T12345", slack_event_id="Ev12345"
            )
            assert claimed is False
            processed = await service.mark_event_receipt(
                tenant_id=processing_tenant,
                slack_team_id="T12345",
                slack_event_id="Ev12345",
                processing_status="processed",
            )
            latest = await service.get_latest_event_receipt(
                tenant_id=processing_tenant, slack_team_id="T12345", processing_status="processed"
            )
            assert latest.id == processed.id and latest.bot_id == service.bot_id
            assert latest.processed_at is not None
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


async def test_user_link_unlink_is_workspace_shared_bot_scoped_and_relinkable(
    _legacy_lifecycle_database, processing_tenant
):
    from datetime import datetime, timezone

    import sqlalchemy as sa

    from agentflow_core.database.connection import get_database
    from agentflow_core.database.migration_models import SlackBot, SlackInstallation, SlackUserLink

    agent_ids = [str(uuid.uuid4()), str(uuid.uuid4())]
    bots = [SlackIntegrationService(bot_id=uuid.uuid4()) for _ in agent_ids]
    shared_team, other_team = (f"T{uuid.uuid4().hex}" for _ in range(2))
    original_time = datetime(2020, 1, 1, tzinfo=timezone.utc)
    async with get_async_session() as session:
        session.add_all([Agent(id=id_, name=f"Unlink {id_}") for id_ in agent_ids])
        await session.flush()
        session.add_all(
            [
                SlackBot(id=bot.bot_id, agent_id=agent_id, name="Unlink bot", is_active=False)
                for bot, agent_id in zip(bots, agent_ids, strict=True)
            ]
        )
        await session.flush()
        session.add_all(
            [
                SlackInstallation(
                    bot_id=bot.bot_id,
                    slack_team_id=team,
                    encrypted_bot_token="test-only",
                    archived_at=func.now(),
                )
                for bot, team in ((bots[0], shared_team), (bots[1], shared_team), (bots[1], other_team))
            ]
        )
        await session.commit()
    try:
        shared = await bots[0].upsert_user_link(
            tenant_id=processing_tenant,
            slack_team_id=shared_team,
            slack_user_id="UMEMBER",
            principal_id=canonical_test_user_id("member"),
            email="member@example.test",
            linked_by_user_id="original-admin",
        )
        other = await bots[1].upsert_user_link(
            tenant_id=processing_tenant,
            slack_team_id=other_team,
            slack_user_id="UMEMBER",
            principal_id=canonical_test_user_id("other"),
            email="other@example.test",
            linked_by_user_id="other-admin",
        )
        async with get_async_session() as session:
            await session.execute(
                sa.update(SlackUserLink).where(SlackUserLink.id == shared.id).values(updated_at=original_time)
            )
            await session.commit()
        assert (
            await bots[0].deactivate_user_link(
                tenant_id=processing_tenant, link_id=other.id, updated_by_user_id="unlink-admin"
            )
            is False
        )
        assert (
            await bots[0].deactivate_user_link(
                tenant_id=processing_tenant, link_id=uuid.uuid4(), updated_by_user_id="unlink-admin"
            )
            is False
        )
        statements = []

        def capture(_conn, _cursor, statement, _params, _context, _many):
            statements.append(statement)

        db = await get_database()
        sa.event.listen(db.engine.sync_engine, "before_cursor_execute", capture)
        try:
            assert (
                await bots[0].deactivate_user_link(
                    tenant_id=processing_tenant, link_id=shared.id, updated_by_user_id="unlink-admin"
                )
                is True
            )
        finally:
            sa.event.remove(db.engine.sync_engine, "before_cursor_execute", capture)
        assert len(statements) == 1
        assert statements[0].startswith("UPDATE slack_user_links ")
        async with get_async_session() as session:
            inactive, active = (
                await session.execute(
                    sa.select(SlackUserLink, sa.column("is_active")).where(SlackUserLink.id == shared.id)
                )
            ).one()
            assert inactive.archived_at is not None and active is False
            assert inactive.linked_by_user_id == "unlink-admin"
            assert inactive.updated_at > original_time
            untouched = await session.get(SlackUserLink, other.id)
            assert (untouched.archived_at, untouched.linked_by_user_id) == (None, "other-admin")
        assert (
            await bots[1].deactivate_user_link(
                tenant_id=processing_tenant, link_id=shared.id, updated_by_user_id="second-admin"
            )
            is True
        )
        for bot in bots:
            assert (
                await bot.find_user_link_by_slack_user(
                    tenant_id=processing_tenant, slack_team_id=shared_team, slack_user_id="UMEMBER"
                )
                is None
            )
        replacement = await bots[1].upsert_user_link(
            tenant_id=processing_tenant,
            slack_team_id=shared_team,
            slack_user_id="UMEMBER",
            principal_id=canonical_test_user_id("relinked"),
            email="relinked@example.test",
            linked_by_user_id="relink-admin",
        )
        assert replacement.id != shared.id
        active = await bots[0].find_user_link_by_slack_user(
            tenant_id=processing_tenant, slack_team_id=shared_team, slack_user_id="UMEMBER"
        )
        assert (active.id, active.principal_id) == (replacement.id, canonical_test_user_id("relinked"))
    finally:
        async with get_async_session() as session:
            await session.execute(
                sa.delete(SlackUserLink).where(SlackUserLink.slack_team_id.in_([shared_team, other_team]))
            )
            await session.execute(
                sa.delete(SlackInstallation).where(SlackInstallation.bot_id.in_([bot.bot_id for bot in bots]))
            )
            await session.execute(sa.delete(SlackBot).where(SlackBot.id.in_([bot.bot_id for bot in bots])))
            await session.execute(sa.delete(Agent).where(Agent.id.in_(agent_ids)))
            await session.commit()


async def test_unlinked_user_link_is_hidden_from_readers_and_relinking_makes_the_user_live(
    _legacy_lifecycle_database, processing_tenant
):
    """Fails when an unlinked Slack user link still reaches a reader (bot lookup, admin list, the principal's own
    links, email matching), when the slack_admin response stops computing ``is_active`` from ``archived_at``, when the
    legacy ``is_active`` column stops following ``archived_at``, or when linking again does not make the user live
    (CQ-093)."""
    import sqlalchemy as sa

    from agentflow_core.app.endpoints import slack_admin
    from agentflow_core.database.migration_models import SlackUserLink
    from agentflow_core.slack.user_links import SlackUserLinkNotFoundError, SlackUserLinkService
    from agentflow_core.slack.workspace_access import SlackWorkspaceAccessService
    from tests.fixtures.principals import authenticated_principal_fixture

    bot = SlackIntegrationService(bot_id=uuid.uuid4())
    team = f"T{uuid.uuid4().hex[:12].upper()}"
    principal = canonical_test_user_id(f"archived-{team}")
    email = f"{team.lower()}@example.test"
    admin = authenticated_principal_fixture(
        user_id=canonical_test_user_id("slack-admin"), tenant_name=processing_tenant, token_scopes=("agentflow:admin",)
    )
    links = SlackUserLinkService()

    async def link() -> SlackUserLink:
        return await bot.upsert_user_link(
            tenant_id=processing_tenant,
            slack_team_id=team,
            slack_user_id="UARCHIVE",
            principal_id=principal,
            email=email,
            linked_by_user_id="slack-admin",
        )

    async def readers() -> tuple[bool, int, list[bool], list[str], bool]:
        found = await bot.find_user_link_by_slack_user(
            tenant_id=processing_tenant, slack_team_id=team, slack_user_id="UARCHIVE"
        )
        listed = await bot.list_user_links(tenant_id=processing_tenant, slack_team_id=team)
        response = await slack_admin.list_slack_user_links(slack_team_id=team, current_user=admin, bot_id=bot.bot_id)
        own = await links.list_current(tenant_id=processing_tenant, principal_id=principal)
        matched = await SlackWorkspaceAccessService().matching_principal(
            tenant_id=processing_tenant, team_id=team, user_id="UNEWCOMER", email=email
        )
        return (
            found is not None,
            len(listed),
            [item.is_active for item in response.user_links],
            [row.slack_team_id for row in own],
            matched == principal,
        )

    async def stored() -> list[tuple[bool, bool]]:
        async with get_async_session() as session:
            rows = await session.execute(
                sa.text(
                    "SELECT archived_at IS NULL, is_active FROM slack_user_links "
                    "WHERE slack_team_id = :team ORDER BY created_at"
                ),
                {"team": team},
            )
            return [tuple(row) for row in rows]

    try:
        first = await link()
        assert await readers() == (True, 1, [True], [team], True)

        unlinked = await links.unlink_current(tenant_id=processing_tenant, principal_id=principal, slack_team_id=team)
        assert unlinked.id == first.id and unlinked.archived_at is not None
        assert slack_admin._user_link_response(unlinked).is_active is False
        assert await readers() == (False, 0, [], [], False)
        with pytest.raises(SlackUserLinkNotFoundError):
            await links.unlink_current(tenant_id=processing_tenant, principal_id=principal, slack_team_id=team)
        assert await stored() == [(False, False)]

        relinked = await link()
        assert relinked.id != first.id and relinked.archived_at is None
        assert await readers() == (True, 1, [True], [team], True)
        assert await stored() == [(False, False), (True, True)]
    finally:
        async with get_async_session() as session:
            await session.execute(sa.delete(SlackUserLink).where(SlackUserLink.slack_team_id == team))
            await session.commit()


@pytest.mark.parametrize(
    "pending_file_error,workspace_member",
    [(None, False), ("file_not_found", False), ("file_deleted", False), (None, True)],
)
async def test_file_delivery_resumes_saved_upload_without_regenerating_and_rejects_relinked_user(
    processing_tenant, monkeypatch, pending_file_error, workspace_member
):
    from unittest.mock import AsyncMock

    import httpx
    from slack_sdk.errors import SlackApiError
    import sqlalchemy as sa

    from agentflow_core.config.settings import settings
    from agentflow_core.database.migration_models import Attachment, PersistenceOutbox
    from agentflow_core.database.outbox_contract import TerminalOutboxError
    from agentflow_core.outbox_service import _apply_with_claim
    from agentflow_core.slack import file_delivery

    monkeypatch.setenv("ENCRYPTION_KEY", "0" * 64)
    monkeypatch.setattr(settings, "AUTH0_ISSUER", "https://tenant.auth0.test")
    monkeypatch.setattr(settings, "SLACK_BROAD_MENTION_POLICY", "block")
    get_encryption_service.cache_clear()
    bot = SlackIntegrationService(bot_id=uuid.uuid4())
    agent_id, conversation_id, image_id, text_id = (str(uuid.uuid4()) for _ in range(4))
    # The processing tenant outlives each case; a workspace of its own keeps the relink below from leaking.
    team_id = f"T{uuid.uuid4().hex[:12].upper()}"
    async with get_async_session() as session:
        session.add(Agent(id=agent_id, name=f"Output agent {agent_id}"))
        await session.commit()
        session.add(
            Conversation(
                id=conversation_id,
                origin_type="user_chat",
                agent_id=agent_id,
                owner_user_id=canonical_test_user_id("author"),
            )
        )
        await session.commit()
        session.add_all(
            [
                Attachment(
                    id=file_id,
                    conversation_id=conversation_id,
                    filename=filename,
                    content_type=content_type,
                    file_type=extension,
                    file_size=3,
                    extra_metadata={"s3_key": "test-only"},
                )
                for file_id, filename, content_type, extension in (
                    (image_id, "image.png", "image/png", "png"),
                    (text_id, "notes.txt", "text/plain", "txt"),
                )
            ]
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
        slack_team_id=team_id,
        bot_token="xoxb-test-only",
        app_id="AOUTPUT",
        installed_by_user_id="test-admin",
    )
    from agentflow_core.slack.identity import slack_member_identity
    from agentflow_core.slack.workspace_access import SlackWorkspaceAccessService

    author_id = (
        slack_member_identity(team_id, "UAUTHOR").user_id if workspace_member else canonical_test_user_id("author")
    )
    if workspace_member:
        await SlackWorkspaceAccessService().set_enabled(
            tenant_id=processing_tenant, team_id=team_id, enabled=True, updated_by="test-admin"
        )
    else:
        await bot.upsert_user_link(
            tenant_id=processing_tenant,
            slack_team_id=team_id,
            slack_user_id="UAUTHOR",
            principal_id=author_id,
            email="author@example.test",
        )
    slack_ids = {"image.png": "FIMAGE", "notes.txt": "FTEXT"}
    # An existing private completion must not be repeated when only the post needs retrying.
    completed = set(slack_ids.values()) if pending_file_error is None else set()
    # Slack processes a privately completed upload asynchronously; each file needs one more files.info to finish.
    processing = set()
    shares = {}
    complete_calls, post_calls, http_uploads, delete_calls = [], [], [], []
    progress_deleted = False
    fail_text_upload = True

    class Slack:
        async def users_info(self, *, user):
            assert user == "UAUTHOR"
            return {
                "ok": True,
                "user": {
                    "id": user,
                    "team_id": team_id,
                    "deleted": False,
                    "is_bot": False,
                    "profile": {"real_name": "Alec"},
                },
            }

        async def files_getUploadURLExternal(self, *, filename, length):
            nonlocal fail_text_upload
            assert length == 3
            if filename == "notes.txt" and fail_text_upload:
                fail_text_upload = False
                raise ConnectionError("second upload temporarily unavailable")
            return {"upload_url": f"https://files.slack.com/upload/{filename}", "file_id": slack_ids[filename]}

        async def files_info(self, *, file):
            if file not in completed:
                raise SlackApiError("Upload is not finalized", {"ok": False, "error": pending_file_error})
            metadata = {"shares": shares.get(file, {}), "permalink": f"https://slack.test/files/{file}"}
            if file in processing:
                processing.discard(file)
                return {"file": metadata}
            return {"file": {**metadata, "mimetype": "image/png" if file == "FIMAGE" else "text/plain"}}

        async def files_completeUploadExternal(self, **kwargs):
            complete_calls.append(kwargs)
            completed.update(file["id"] for file in kwargs["files"])
            processing.update(file["id"] for file in kwargs["files"])
            return {"ok": True}

        async def chat_delete(self, **kwargs):
            nonlocal progress_deleted
            assert shares, "Keep progress until the response has been posted"
            delete_calls.append(kwargs)
            if not progress_deleted:
                progress_deleted = True
                raise TimeoutError("delete response lost")
            raise SlackApiError("Already deleted", {"ok": False, "error": "message_not_found"})

        async def chat_postMessage(self, **kwargs):
            post_calls.append(kwargs)
            assert completed == {"FIMAGE", "FTEXT"}
            assert not processing, "Image blocks must reference only processed files"
            for file in completed:
                shares[file] = {"private": {"COUTPUT": [{"thread_ts": None}]}}
            # Slack accepted the entire ordered response, but its acknowledgement was lost.
            raise TimeoutError("post response lost")

    def accept_upload(request):
        http_uploads.append((request.url.path, request.content))
        return httpx.Response(200)

    monkeypatch.setattr(file_delivery, "AsyncWebClient", lambda **_kwargs: Slack())
    monkeypatch.setattr(
        file_delivery,
        "download_attachment_bytes",
        AsyncMock(side_effect=lambda metadata, **_: {image_id: b"png", text_id: b"txt"}[metadata["file_id"]]),
    )
    real_http = httpx.AsyncClient
    monkeypatch.setattr(
        file_delivery,
        "create_http_client",
        lambda **kwargs: real_http(**kwargs, transport=httpx.MockTransport(accept_upload)),
    )
    delivery = file_delivery.SlackResponseDelivery(
        tenant_id=processing_tenant,
        bot_id=bot.bot_id,
        team_id=team_id,
        channel_id="COUTPUT",
        thread_ts=None,
        user_id="UAUTHOR",
        principal_user_id=author_id,
        conversation_id=conversation_id,
        parts=[
            file_delivery.SlackOutputPart(kind=kind, value=value)
            for kind, value in (
                ("text", "**Before** <!here>"),
                ("file", image_id),
                ("text", "Between files"),
                ("file", text_id),
                ("text", "**After**"),
            )
        ],
        file_ids=[image_id, text_id],
        progress_ts="progress-ts",
    )

    async def pending_delivery():
        async with get_async_session() as session:
            return (
                await session.execute(
                    sa.select(PersistenceOutbox).where(
                        PersistenceOutbox.payload["conversation_id"].astext == conversation_id
                    )
                )
            ).scalar_one_or_none()

    async def apply(row):
        await _apply_with_claim(str(row.id), row.handler, row.payload)

    async def retry(row):
        # Advance only this receipt's retry deadline; production backoff remains unchanged.
        async with get_async_session() as session:
            await session.execute(
                sa.update(PersistenceOutbox).where(PersistenceOutbox.id == row.id).values(next_retry_at=sa.func.now())
            )
            await session.commit()
        await apply(row)

    await file_delivery.queue_response_delivery(delivery)
    await apply(await pending_delivery())
    checkpoint = await pending_delivery()
    assert checkpoint.handler == "slack_upload_file"
    assert checkpoint.payload["uploads"] == {
        image_id: {"slack_file_id": "FIMAGE", "filename": "image.png", "content_type": "image/png"}
    }
    await apply(checkpoint)
    failed = await pending_delivery()
    assert failed.id == checkpoint.id
    assert failed.attempts == 1
    assert "second upload temporarily unavailable" in failed.last_error
    assert failed.payload == checkpoint.payload
    # Keep the early-retry check deterministic even on a slow host.
    async with get_async_session() as session:
        await session.execute(
            sa.update(PersistenceOutbox)
            .where(PersistenceOutbox.id == failed.id)
            .values(next_retry_at=sa.func.now() + sa.text("INTERVAL '1 hour'"))
        )
        await session.commit()
    await apply(failed)
    deferred = await pending_delivery()
    assert deferred.id == failed.id
    assert deferred.handler == failed.handler
    assert deferred.attempts == failed.attempts
    assert deferred.payload == failed.payload
    assert http_uploads == [("/upload/image.png", b"png")]
    await retry(deferred)
    saved = await pending_delivery()
    assert saved.handler == "slack_share_file"
    assert saved.payload["uploads"][image_id] == checkpoint.payload["uploads"][image_id]
    assert saved.payload["uploads"][text_id] == {
        "slack_file_id": "FTEXT",
        "filename": "notes.txt",
        "content_type": "text/plain",
    }
    await apply(saved)
    uncertain = await pending_delivery()
    assert uncertain.id == saved.id
    assert uncertain.attempts == 1
    assert "post response lost" in uncertain.last_error
    assert delete_calls == []
    await retry(uncertain)
    cleanup_pending = await pending_delivery()
    assert cleanup_pending.id == saved.id
    assert cleanup_pending.attempts == 2
    assert "delete response lost" in cleanup_pending.last_error
    await retry(cleanup_pending)
    assert await pending_delivery() is None
    assert delete_calls == [{"channel": "COUTPUT", "ts": "progress-ts"}] * 2
    assert complete_calls == ([] if pending_file_error is None else [{"files": [{"id": "FIMAGE"}, {"id": "FTEXT"}]}])
    assert post_calls == [
        {
            "channel": "COUTPUT",
            "thread_ts": None,
            "text": "**Before** &lt;!here&gt;\nimage.png\nBetween files\nnotes.txt\n**After**",
            "blocks": [
                {"type": "markdown", "text": "**Before** &lt;!here&gt;"},
                {"type": "image", "slack_file": {"id": "FIMAGE"}, "alt_text": "image.png"},
                {"type": "markdown", "text": "Between files"},
                {"type": "markdown", "text": "[notes.txt](https://slack.test/files/FTEXT)"},
                {"type": "markdown", "text": "**After**"},
            ],
        }
    ]
    assert http_uploads == [("/upload/image.png", b"png"), ("/upload/notes.txt", b"txt")]
    # Relinking the Slack user to another principal requires removing the old link first (#1066).
    author_link = await bot.find_user_link_by_slack_user(
        tenant_id=processing_tenant, slack_team_id=team_id, slack_user_id="UAUTHOR"
    )
    if workspace_member:
        assert author_link is None
        await SlackWorkspaceAccessService().set_enabled(
            tenant_id=processing_tenant, team_id=team_id, enabled=False, updated_by="test-admin"
        )
        with pytest.raises(TerminalOutboxError, match="no longer linked or authorized"):
            async with get_async_session() as session:
                await file_delivery.share_file(saved.payload, session=session)
        await SlackWorkspaceAccessService().set_enabled(
            tenant_id=processing_tenant, team_id=team_id, enabled=True, updated_by="test-admin"
        )
    else:
        assert author_link is not None
        assert await bot.deactivate_user_link(
            tenant_id=processing_tenant, link_id=author_link.id, updated_by_user_id=canonical_test_user_id("admin")
        )
    await bot.upsert_user_link(
        tenant_id=processing_tenant,
        slack_team_id=team_id,
        slack_user_id="UAUTHOR",
        principal_id=canonical_test_user_id("other"),
        email="other@example.test",
    )
    with pytest.raises(TerminalOutboxError, match="no longer linked"):
        async with get_async_session() as session:
            await file_delivery.share_file(saved.payload, session=session)
    assert len(post_calls) == 1
    get_encryption_service.cache_clear()


async def test_durable_slash_jobs_use_each_bound_agent_and_linked_human(processing_tenant, monkeypatch):
    from unittest.mock import AsyncMock

    import sqlalchemy as sa

    from agentflow_core.app.channel_runtime import AgentFlowChannelRuntimeService
    from agentflow_core.app.slack_http_dispatcher import register_app_slack_turn_handler_factory
    from agentflow_core.config.settings import settings
    from agentflow_core.slack import http_dispatcher
    from agentflow_core.slack.commands import SlackCommand
    from agentflow_core.slack.jobs import process_slack_turn_job
    from agentflow_core.slack.turn_job import SlackTurnJob, queue_slack_turn

    monkeypatch.setenv("ENCRYPTION_KEY", "0" * 64)
    monkeypatch.setattr(settings, "AUTH0_ISSUER", "https://tenant.auth0.test")
    get_encryption_service.cache_clear()
    actor = canonical_test_user_id("requester")
    agents = [str(uuid.uuid4()) for _ in range(2)]
    async with get_async_session() as session:
        session.add_all([Agent(id=id, name=f"Command agent {id}") for id in agents])
        await session.commit()
    calls = []
    clients = {}

    async def chat(*, request, id, current_user, credentials):
        assert current_user.runtime_budget_context.funder_subject.subject_id == processing_tenant
        from agentflow_core.slack.identity import slack_bot_identity

        payer = slack_bot_identity(processing_tenant, uuid.UUID(request.origin_metadata["slack_bot_id"])).user_id
        assert current_user.runtime_budget_context.guardrail_identity.user_id == payer
        assert current_user.runtime_budget_context.charged_principal_id == payer
        assert current_user.runtime_budget_context.actor_subject.subject_id == actor
        calls.append((id, current_user.user_id, request.message, request.origin_metadata["slack_bot_id"]))
        return {"conversation_id": "unused-text-only", "assistant_message": "An ordinary agent reply"}

    def client(token):
        result = SimpleNamespace(
            chat_postEphemeral=AsyncMock(return_value={"ok": True}),
            chat_postMessage=AsyncMock(side_effect=[{"ok": True, "ts": "progress-ts"}, {"ok": True, "ts": "reply-ts"}]),
            chat_delete=AsyncMock(return_value={"ok": True}),
        )
        clients[token] = result
        return result

    from types import SimpleNamespace

    monkeypatch.setattr(
        "agentflow_core.app.slack_http_dispatcher.AgentFlowChannelRuntimeService",
        lambda **kwargs: AgentFlowChannelRuntimeService(**kwargs, agent_chat_func=chat),
    )
    monkeypatch.setattr(http_dispatcher, "AsyncWebClient", lambda *, token: client(token))
    monkeypatch.setattr(http_dispatcher.slack_turn_handler_factory_slot, "value", None)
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
            principal_id=canonical_test_user_id("requester"),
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
        assert calls[-1] == (agent_id, actor, f"/command{index} request {index}", str(service.bot_id))
        assert clients[f"xoxb-command-{index}"].chat_postMessage.await_count == 2
        root = clients[f"xoxb-command-{index}"].chat_postMessage.await_args_list[0].kwargs
        assert root["text"] == f"<@UREQUESTER> started /command{index}"
        assert clients[f"xoxb-command-{index}"].chat_postMessage.await_args_list[1].kwargs["thread_ts"] == "progress-ts"
        clients[f"xoxb-command-{index}"].chat_delete.assert_not_awaited()
    assert len(calls) == 2

    # An expired execution lease must not replay an agent with potentially paid or external actions.
    from datetime import datetime, timedelta, timezone

    from agentflow_core.batch.job_store import mark_processing, recover_stale_batch_jobs

    interrupted_id = await queue_slack_turn(tenant_id=processing_tenant, request=job, delivery_id=str(uuid.uuid4()))
    assert await mark_processing(interrupted_id) is not None
    async with get_async_session() as session:
        await session.execute(
            sa.text("UPDATE batch_jobs SET lease_expires_at=:expired WHERE id=:id"),
            {"id": interrupted_id, "expired": datetime.now(timezone.utc) - timedelta(minutes=1)},
        )
        await session.commit()
    await recover_stale_batch_jobs()
    async with get_async_session() as session:
        status = (
            await session.execute(sa.text("SELECT status FROM batch_jobs WHERE id=:id"), {"id": interrupted_id})
        ).scalar_one()
    assert status == "failed"
    await process_slack_turn_job(job_id=interrupted_id, tenant_id=processing_tenant, request_payload=config)
    assert len(calls) == 2
    get_encryption_service.cache_clear()


async def test_workspace_access_authorizes_unlinked_members_and_seeds_distinct_bot_budgets(
    processing_tenant, monkeypatch
):
    """Workspace access persists across bots; membership never grants personal integration credentials."""
    from decimal import Decimal
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from fastapi import FastAPI
    import httpx
    import sqlalchemy as sa

    from agentflow_core.app.channel_runtime import AgentFlowChannelRuntimeService
    from agentflow_core.app.endpoints import budget, slack_admin
    from agentflow_core.context.tool_context import current_auth_principal, get_effective_user_subject
    from agentflow_core.database.migration_models import SlackUserLink, UserBudgetConfig
    from agentflow_core.identity.principal import AuthenticatedPrincipal
    from agentflow_core.slack.identity import slack_bot_identity, slack_member_identity
    from agentflow_core.slack.turn_handler import SlackAgentTurnHandler
    from agentflow_core.slack.workspace_access import SlackWorkspaceAccessService
    from agentflow_core.tool_auth import require_tool_runtime_policy
    from tests.fixtures.principals import authenticated_principal_fixture

    monkeypatch.setenv("ENCRYPTION_KEY", "0" * 64)
    get_encryption_service.cache_clear()
    services = [SlackIntegrationService(bot_id=uuid.uuid4()) for _ in range(2)]
    team, member_id = "TWORKSPACE", "UALEC"
    ids = [str(uuid.uuid4()), str(uuid.uuid4())]
    async with get_async_session() as session:
        session.add_all([Agent(id=id_, name=f"Workspace bot {i}") for i, id_ in enumerate(ids)])
        await session.commit()
    for i, service in enumerate(services):
        await service.save_bot(
            tenant_id=processing_tenant,
            agent_id=ids[i],
            name=f"Bot {i}",
            commands=[],
            bot_scopes=["chat:write", "users:read", "users:read.email"],
            is_active=True,
            updated_by_user_id="owner",
        )
        await service.save_installation(
            tenant_id=processing_tenant,
            slack_team_id=team,
            bot_token=f"xoxb-local-{i}",
            app_id=f"ALOCAL{i}",
            installed_by_user_id="owner",
            bot_scopes=["chat:write"],
        )
    admin = authenticated_principal_fixture(
        user_id="owner", tenant_name=processing_tenant, token_scopes=("agentflow:admin",)
    )
    api = FastAPI()
    api.include_router(slack_admin.router)
    api.include_router(budget.router)
    api.dependency_overrides[slack_admin.get_current_principal] = lambda: admin
    api.dependency_overrides[budget.resolve_scoped_budget_principal] = lambda: admin
    policy = SlackWorkspaceAccessService()
    bot_ids = [slack_bot_identity(processing_tenant, service.bot_id).user_id for service in services]
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api), base_url="http://test") as client:
        path = f"/admin/slack/workspaces/{team}/access"
        response = await client.put(path, params={"bot_id": str(services[0].bot_id)}, json={"enabled": True})
        assert response.status_code == 409
        assert not await policy.enabled(tenant_id=processing_tenant, team_id=team)
        for i, service in enumerate(services):
            await service.save_installation(
                tenant_id=processing_tenant,
                slack_team_id=team,
                bot_token=f"xoxb-local-{i}",
                app_id=f"ALOCAL{i}",
                installed_by_user_id="owner",
                bot_scopes=["chat:write", "users:read", "users:read.email"],
            )
        response = await client.put(path, params={"bot_id": str(services[0].bot_id)}, json={"enabled": True})
        assert response.status_code == 200, response.text
        for i, service in enumerate(services):
            result = await client.get(path, params={"bot_id": str(service.bot_id)})
            assert result.json() == {
                "enabled": True,
                "slack_team_id": team,
                "bot_principal_id": bot_ids[i],
                "missing_scopes": [],
            }
        human_caps_off = admin.model_copy(
            update={
                "runtime_budget_context": admin.runtime_budget_context.model_copy(
                    update={"enabled_guardrail_kinds": ()}
                )
            }
        )
        api.dependency_overrides[budget.resolve_scoped_budget_principal] = lambda: human_caps_off
        saved = await client.put("/admin/budget/users", json={"user_id": bot_ids[0], "user_cap_usd": "7.50"})
        assert saved.status_code == 200, saved.text
        reloaded = await client.post("/admin/budget/users/query", json={"user_ids": bot_ids})
        assert reloaded.status_code == 200, reloaded.text
        assert {row["user_id"]: row["user_cap_usd"] for row in reloaded.json()["users"]}[bot_ids[0]] == 7.5
        denied = await client.post("/admin/budget/users/query", json={"user_ids": [admin.user_id]})
        assert denied.status_code == 404
    await policy.set_enabled(tenant_id=processing_tenant, team_id=team, enabled=True, updated_by=admin.user_id)
    async with get_async_session() as session:
        assert await session.scalar(
            sa.select(UserBudgetConfig.monthly_budget_usd).where(UserBudgetConfig.user_id == bot_ids[0])
        ) == Decimal("7.50")
        assert await session.scalar(sa.select(sa.func.count()).select_from(SlackUserLink)) == 0

    slack = SimpleNamespace(
        users_info=AsyncMock(
            return_value={
                "ok": True,
                "user": {
                    "id": member_id,
                    "team_id": team,
                    "is_bot": False,
                    "deleted": False,
                    "profile": {"real_name": "Alec", "email": "alec@workspace.test"},
                },
            }
        )
    )
    for i, service in enumerate(services):
        handler = SlackAgentTurnHandler(
            tenant_id=processing_tenant,
            slack_client=slack,
            runtime_factory=AgentFlowChannelRuntimeService,
            integration_service=service,
        )
        resolved = await handler._resolve_turn_context(slack_team_id=team, slack_user_id=member_id)
        assert resolved.principal_user_id == slack_member_identity(team, member_id).user_id
        assert resolved.charged_principal_id == bot_ids[i]
        principal = AuthenticatedPrincipal(
            identity=slack_member_identity(team, member_id), tenant_name=processing_tenant
        )
        token = current_auth_principal.set(principal)
        try:
            assert get_effective_user_subject() is None
            for auth in ("internal", "user"):
                with pytest.raises(ValueError, match="connected personal account"):
                    require_tool_runtime_policy(tool_name="personal", auth=auth, supports_async=False, blocking=True)
            assert (
                require_tool_runtime_policy(
                    tool_name="generate_image", auth="service", supports_async=True, blocking=True
                )
                == "service"
            )
        finally:
            current_auth_principal.reset(token)
    async with get_async_session() as session:
        assert await session.scalar(sa.select(sa.func.count()).select_from(SlackUserLink)) == 0
    await policy.set_enabled(tenant_id=processing_tenant, team_id=team, enabled=False, updated_by=admin.user_id)
    resolved = await handler._resolve_turn_context(slack_team_id=team, slack_user_id=member_id)
    assert resolved.principal_user_id is None
    get_encryption_service.cache_clear()


async def test_admin_bot_on_off_switch_round_trips(processing_tenant, monkeypatch):
    """Fails when the admin API loses a bot's on/off switch: set false, read false, set true, read true.

    ``slack_bots.is_active`` is an operational toggle, not lifecycle state (exempt from DATA-5/lifecycle-flag)."""
    from fastapi import FastAPI
    import httpx

    from agentflow_core.app.endpoints import slack_admin
    from tests.fixtures.principals import authenticated_principal_fixture

    monkeypatch.setenv("ENCRYPTION_KEY", "0" * 64)
    get_encryption_service.cache_clear()
    agent_id = str(uuid.uuid4())
    async with get_async_session() as session:
        session.add(Agent(id=agent_id, name="Toggle bot agent"))
        await session.commit()
    admin = authenticated_principal_fixture(
        user_id="owner", tenant_name=processing_tenant, token_scopes=("agentflow:admin",)
    )
    api = FastAPI()
    api.include_router(slack_admin.router)
    api.dependency_overrides[slack_admin.get_current_principal] = lambda: admin
    body = {"agent_id": agent_id, "name": "Toggle bot", "commands": [], "bot_scopes": ["chat:write"]}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api), base_url="http://test") as client:
        created = await client.post("/admin/slack/bots", json={**body, "is_active": True})
        assert created.status_code == 201, created.text
        bot_id = created.json()["id"]
        for state in (False, True):
            saved = await client.put(f"/admin/slack/bots/{bot_id}", json={**body, "is_active": state})
            assert saved.status_code == 200, saved.text
            assert saved.json()["is_active"] is state
            listed = await client.get("/admin/slack/bots")
            assert listed.status_code == 200, listed.text
            assert {bot["id"]: bot["is_active"] for bot in listed.json()}[bot_id] is state
