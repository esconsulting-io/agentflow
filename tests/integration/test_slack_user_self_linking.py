from __future__ import annotations

import asyncio
import contextlib
from datetime import timedelta
import os
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlsplit
from uuid import UUID, uuid4

from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import HTTPException
import httpx
import jwt
import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from agentflow_core.app.endpoints import slack_admin
from agentflow_core.database.connection import get_async_session, get_database, parse_database_url
from agentflow_core.database.migration_models import Agent, OAuthFlowState, SlackBot, SlackUserLink
from agentflow_core.database.postgresql import PostgreSQLSessionPool
from agentflow_core.database.slack_user_link_store import WorkspaceIdentityConflict, bind_workspace_identity
from agentflow_core.oauth.flow_states import new_flow_state
from agentflow_core.slack import user_links as service_module
from agentflow_core.slack.slack_integration_service import SlackIntegrationService
from agentflow_core.slack.user_links import (
    SlackUserLinkConfigurationError,
    SlackUserLinkConflictError,
    SlackUserLinkService,
    SlackUserLinkStateError,
    _openid_access_token_hash,
    _sha256_hex,
)
from agentflow_core.utils.datetime_utils import utc_now_aware
from agentflow_core.utils.encryption import get_encryption_service
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id

pytestmark = [
    pytest.mark.integration,
    pytest.mark.database,
]


def _bind_database(service: SlackUserLinkService, database: PostgreSQLSessionPool) -> None:
    @contextlib.asynccontextmanager
    async def database_for_tenant(_tenant_id: str):
        yield database

    service._database_for_tenant = database_for_tenant  # type: ignore[method-assign]


async def test_slack_user_link_state_and_identity_conflicts_are_concurrency_safe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database = PostgreSQLSessionPool(parse_database_url(os.environ["DATABASE_URL"]))
    await database.initialize()
    service_a = SlackUserLinkService()
    service_b = SlackUserLinkService()
    _bind_database(service_a, database)
    _bind_database(service_b, database)
    monkeypatch.setattr(
        service_module,
        "get_encryption_service",
        lambda: SimpleNamespace(decrypt=lambda value: "verifier" if value == "encrypted-verifier" else None),
    )

    suffix = uuid4().hex[:12].upper()
    state = f"state-{suffix}"
    team_id = f"T{suffix}"
    principal_a = canonical_test_user_id(f"auth0|alice-{suffix}")
    principal_b = canonical_test_user_id(f"auth0|bob-{suffix}")
    redirect_uri = f"https://app.example.com/slack/{suffix}"
    agent_id, bot_id = f"state-agent-{suffix}", uuid4()

    try:
        async with database.async_session_factory() as session:
            session.add(Agent(id=agent_id, name=agent_id))
            await session.flush()
            session.add(SlackBot(id=bot_id, agent_id=agent_id, name=f"State bot {suffix}"))
            await session.flush()
            session.add(
                new_flow_state(
                    kind="slack_user_link",
                    state=state,
                    tenant_id="tenant-a",
                    user_id=principal_a,
                    bot_id=bot_id,
                    redirect_uri=redirect_uri,
                    payload={
                        "expected_slack_team_id": team_id,
                        "nonce_hash": "n" * 64,
                        "encrypted_code_verifier": "encrypted-verifier",
                    },
                    expires_at=utc_now_aware() + timedelta(days=1),
                    created_at=utc_now_aware(),
                )
            )
            await session.commit()

        # Another tenant's state never meets this one: _consume_state opens the named tenant's own database.

        state_results = await asyncio.gather(
            service_a._consume_state(
                tenant_id="tenant-a",
                principal_id=principal_a,
                state=state,
                redirect_uri=redirect_uri,
            ),
            service_b._consume_state(
                tenant_id="tenant-a",
                principal_id=principal_a,
                state=state,
                redirect_uri=redirect_uri,
            ),
            return_exceptions=True,
        )
        assert sum(not isinstance(result, Exception) for result in state_results) == 1
        assert sum(isinstance(result, SlackUserLinkStateError) for result in state_results) == 1

        link_results = await asyncio.gather(
            service_a._establish_link(
                tenant_id="tenant-a",
                principal_id=principal_a,
                slack_team_id=team_id,
                slack_user_id=f"U{suffix}A",
            ),
            service_b._establish_link(
                tenant_id="tenant-a",
                principal_id=principal_a,
                slack_team_id=team_id,
                slack_user_id=f"U{suffix}B",
            ),
            return_exceptions=True,
        )
        assert sum(not isinstance(result, Exception) for result in link_results) == 1
        assert sum(isinstance(result, SlackUserLinkConflictError) for result in link_results) == 1

        # Two independent valid callbacks for the exact same link both succeed.
        retries = await asyncio.gather(
            *(
                service._establish_link(
                    tenant_id="tenant-a", principal_id=principal_b, slack_team_id=team_id, slack_user_id=f"U{suffix}C"
                )
                for service in (service_a, service_b)
            )
        )
        assert retries[0].id == retries[1].id

        with pytest.raises(SlackUserLinkConflictError):
            await service_a._establish_link(
                tenant_id="tenant-a",
                principal_id=principal_b,
                slack_team_id=team_id,
                slack_user_id=next(
                    result.slack_user_id for result in link_results if not isinstance(result, Exception)
                ),
            )
    finally:
        async with database.async_session_factory() as session:
            await session.execute(sa.delete(OAuthFlowState).where(OAuthFlowState.state_hash == _sha256_hex(state)))
            await session.execute(sa.delete(SlackUserLink).where(SlackUserLink.slack_team_id == team_id))
            await session.execute(sa.delete(SlackBot).where(SlackBot.id == bot_id))
            await session.execute(sa.delete(Agent).where(Agent.id == agent_id))
            await session.commit()
        await database.close()


async def test_a_retry_refused_by_the_principal_index_returns_the_link_the_other_retry_stored(
    processing_tenant: str,  # noqa: ARG001 - binds the tenant database
) -> None:
    """Fails when one of two simultaneous callbacks for the same link reports an identity conflict.

    ON CONFLICT covers the Slack-user index only. When both inserts are in flight, PostgreSQL can refuse the second
    through the principal index. That window is inside one statement, so the session stages it: the other callback
    commits, then this one's first insert runs into the principal index. The retry is the store's own.
    """
    team_id, principal_id = f"T{uuid4().hex[:12].upper()}", canonical_test_user_id(f"auth0|retry-{uuid4().hex}")
    link = {"team_id": team_id, "slack_user_id": "URETRY", "principal_id": principal_id, "linked_by": principal_id}
    stored: list[UUID] = []

    class LosingSession(AsyncSession):
        async def scalar(self, statement, *args, **kwargs):
            if not stored:
                async with get_async_session() as other, other.begin():
                    stored.append((await bind_workspace_identity(other, **link)).id)
                statement = sa.insert(SlackUserLink).values(
                    slack_team_id=team_id, slack_user_id="ULOSER", principal_id=principal_id
                )
            return await super().scalar(statement, *args, **kwargs)

    database = await get_database()
    async with LosingSession(database.engine, expire_on_commit=False) as session, session.begin():
        retried = await bind_workspace_identity(session, **link)
        assert [retried.id] == stored
        with pytest.raises(WorkspaceIdentityConflict):
            await bind_workspace_identity(session, **{**link, "slack_user_id": "UOTHER"})


async def test_self_link_uses_the_bot_installed_in_the_workspace_without_a_default_bot(processing_tenant, monkeypatch):
    monkeypatch.setenv("ENCRYPTION_KEY", "0" * 64)
    get_encryption_service.cache_clear()
    redirect_uri = "https://app.example.com/settings/slack/user-callback"
    monkeypatch.setattr(service_module.settings, "SLACK_USER_LINK_REDIRECT_URIS", redirect_uri)
    suffix = uuid4().hex[:10].upper()
    team_id, bare_team_id, other_team_id = f"T{suffix}A", f"T{suffix}B", f"T{suffix}C"
    principal_id = canonical_test_user_id(f"auth0|workspace-linker-{suffix}")
    agent_id = str(uuid4())
    retired, installed = SlackIntegrationService(bot_id=uuid4()), SlackIntegrationService(bot_id=uuid4())
    signing_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    token_requests: list[dict[str, list[str]]] = []
    try:
        async with get_async_session() as session:
            session.add(Agent(id=agent_id, name=f"Workspace bot agent {suffix}"))
            await session.commit()
        # The retired bot is installed first; an inactive bot never serves a self-link.
        for index, service in enumerate((retired, installed)):
            await service.save_bot(
                tenant_id=processing_tenant,
                agent_id=agent_id,
                name=f"Workspace bot {index}",
                commands=[f"/ws{index}"],
                bot_scopes=["commands", "chat:write"],
                is_active=True,
                updated_by_user_id="slack-owner",
            )
            await service.save_app_settings(
                tenant_id=processing_tenant,
                updated_by_user_id="slack-owner",
                client_id=f"client-{suffix}-{index}",
                client_secret=f"secret-{suffix}-{index}",
                signing_secret=f"signing-{suffix}-{index}",
            )
            await service.save_installation(
                tenant_id=processing_tenant,
                slack_team_id=team_id,
                bot_token=f"xoxb-{suffix}-{index}",
                app_id=f"A{suffix}{index}",
                installed_by_user_id="slack-owner",
            )
        await retired.save_installation(
            tenant_id=processing_tenant,
            slack_team_id=bare_team_id,
            bot_token=f"xoxb-{suffix}-bare",
            app_id=f"A{suffix}0",
            installed_by_user_id="slack-owner",
        )
        await installed.save_installation(
            tenant_id=processing_tenant,
            slack_team_id=other_team_id,
            bot_token=f"xoxb-{suffix}-other",
            app_id=f"A{suffix}1",
            installed_by_user_id="slack-owner",
        )
        await retired.save_bot(
            tenant_id=processing_tenant,
            agent_id=agent_id,
            name="Workspace bot 0",
            commands=["/ws0"],
            bot_scopes=["commands", "chat:write"],
            is_active=False,
            updated_by_user_id="slack-owner",
        )

        link_service = SlackUserLinkService()
        with pytest.raises(SlackUserLinkConfigurationError, match="not enabled"):
            await link_service.start(
                tenant_id=processing_tenant,
                principal_id=principal_id,
                slack_team_id=bare_team_id,
                redirect_uri=redirect_uri,
            )
        started = await link_service.start(
            tenant_id=processing_tenant,
            principal_id=principal_id,
            slack_team_id=team_id,
            redirect_uri=redirect_uri,
        )
        query = parse_qs(urlsplit(started.authorization_url).query)
        assert query["client_id"] == [f"client-{suffix}-1"]
        assert query["team"] == [team_id]
        async with get_async_session() as session:
            state_row = (
                await session.execute(
                    sa.select(OAuthFlowState).where(OAuthFlowState.state_hash == _sha256_hex(started.state))
                )
            ).scalar_one()
            assert state_row.bot_id == installed.bot_id

        access_token = f"xoxp-{suffix}"
        slack_user_id = f"U{suffix}"
        now = int(time.time())
        id_token = jwt.encode(
            {
                "iss": "https://slack.com",
                "sub": slack_user_id,
                "aud": f"client-{suffix}-1",
                "exp": now + 300,
                "iat": now,
                "nonce": query["nonce"][0],
                "at_hash": _openid_access_token_hash(access_token),
                "https://slack.com/user_id": slack_user_id,
                "https://slack.com/team_id": team_id,
            },
            signing_key,
            algorithm="RS256",
        )

        def slack(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/api/openid.connect.token":
                token_requests.append(parse_qs(request.content.decode()))
                return httpx.Response(
                    200,
                    json={"ok": True, "token_type": "Bearer", "access_token": access_token, "id_token": id_token},
                )
            assert request.url.path == "/api/openid.connect.userInfo"
            assert request.headers["Authorization"] == f"Bearer {access_token}"
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "sub": slack_user_id,
                    "https://slack.com/user_id": slack_user_id,
                    "https://slack.com/team_id": team_id,
                },
            )

        # Slack's JWKS fetch and HTTP transport are the only replaced boundaries.
        monkeypatch.setattr(
            service_module,
            "slack_jwks",
            SimpleNamespace(signing_key=AsyncMock(return_value=SimpleNamespace(key=signing_key.public_key()))),
        )
        async with httpx.AsyncClient(transport=httpx.MockTransport(slack)) as client:
            link = await link_service.complete(
                tenant_id=processing_tenant,
                principal_id=principal_id,
                code="slack-code",
                state=started.state,
                redirect_uri=redirect_uri,
                client=client,
            )
        assert (link.slack_team_id, link.slack_user_id, link.principal_id) == (team_id, slack_user_id, principal_id)
        assert token_requests[0]["client_id"] == [f"client-{suffix}-1"]
        assert token_requests[0]["client_secret"] == [f"secret-{suffix}-1"]

        # The admin current-account link resolves the same workspace bot; no bot_id or default bot is involved.
        admin = authenticated_principal_fixture(
            user_id=principal_id, tenant_name=processing_tenant, token_scopes=("agentflow:admin",)
        )
        admin_link = await slack_admin.link_current_slack_user(
            slack_admin.SlackCurrentUserLinkRequest(slack_team_id=other_team_id, slack_user_id=slack_user_id),
            current_user=admin,
        )
        assert (admin_link.slack_team_id, admin_link.principal_id) == (other_team_id, principal_id)
        with pytest.raises(HTTPException) as missing:
            await slack_admin.link_current_slack_user(
                slack_admin.SlackCurrentUserLinkRequest(slack_team_id=bare_team_id, slack_user_id=slack_user_id),
                current_user=admin,
            )
        assert missing.value.status_code == 404
    finally:
        async with get_async_session() as session:
            await session.execute(
                sa.delete(SlackUserLink).where(SlackUserLink.slack_team_id.in_([team_id, bare_team_id, other_team_id]))
            )
            await session.commit()
        get_encryption_service.cache_clear()
