"""A bound human continuation may use only its exact grant; queued authority never survives."""

from dataclasses import replace
from datetime import timedelta
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
import sqlalchemy as sa

from agentflow_core.context.tool_context import build_internal_proxy_principal
from agentflow_core.execution.mcp_runtime_cache import McpRuntimeCache
from agentflow_core.execution.runtime_context import RuntimeContext
from agentflow_core.integrations.action_completion import complete_integration_action, integration_follow_up_call_id
from agentflow_core.integrations.action_requests import parse_action_request_id
from agentflow_core.integrations.oauth_continuation import _mint_oauth_continuation_authority
from agentflow_core.mcp.service import McpService
from agentflow_core.tools.mcp_runtime import _McpAuthRequiredError, resolve_mcp_server_credentials
from agentflow_core.tools.runtime_context import ToolRuntimeSnapshot, build_tool_runtime_context
from agentflow_core.utils.datetime_utils import utc_now_aware
from agentflow_core.utils.encryption import get_encryption_service
from tests.fixtures.principals import set_full_context_fixture
from tests.integration.test_integration_action_completion import card as card

pytestmark = [pytest.mark.integration, pytest.mark.database]


@pytest.fixture(autouse=True)
def local_model_availability(monkeypatch):
    from agentflow_core.tenant_models.tenant_llm_service import get_tenant_llm_service

    monkeypatch.setattr(
        get_tenant_llm_service(), "platform_credentialed_providers", AsyncMock(return_value=frozenset({"openai"}))
    )


async def test_owned_oauth_continuation_is_exact_and_never_restored_from_payload(card, monkeypatch):
    monkeypatch.setenv("ENCRYPTION_KEY", "0" * 64)
    get_encryption_service.cache_clear()
    try:
        await complete_integration_action(request_id=card.request_id, entry_id=card.entry_id, principal=card.principal)
        server_id = card.entry_id.removeprefix("mcp:")
        grant_id = str(uuid4())
        flow_id = "fixture-consumed-oauth-flow"
        async with card.db.async_session_factory() as session, session.begin():
            await session.execute(sa.text("UPDATE mcp_servers SET auth_type='oauth' WHERE id=:id"), {"id": server_id})
            await session.execute(
                sa.text("""
                INSERT INTO oauth_flow_states(state_hash,flow_kind,server_id,user_id,redirect_uri,
                    payload,expires_at,consumed_at,flow_status,credential_grant_id)
                VALUES (encode(sha256(convert_to(:state,'UTF8')),'hex'),'mcp_server',:server,:user,
                    'https://app.example.com/callback','{}',:expires,:now,'completed',:grant)
            """),
                {
                    "state": flow_id,
                    "server": server_id,
                    "user": card.user_id,
                    "grant": grant_id,
                    "now": utc_now_aware(),
                    "expires": utc_now_aware() - timedelta(minutes=10),
                },
            )
            await session.execute(
                sa.text("""UPDATE integration_action_requests
                SET action_flow_id=:flow,action_entry_id=:entry,credential_grant_id=:grant WHERE id=:id"""),
                {
                    "flow": flow_id,
                    "entry": card.entry_id,
                    "grant": grant_id,
                    "id": parse_action_request_id(card.request_id),
                },
            )
        credential = await McpService.upsert_credential(
            server_id=server_id,
            credential_scope="user",
            user_id=card.user_id,
            auth_type="oauth",
            oauth_grant_id=grant_id,
            payload={"tokens": {"access_token": "synthetic-continuation-token", "token_type": "Bearer"}},
        )
        proxy = build_internal_proxy_principal(tenant_id=card.tenant, user_id=card.user_id)
        set_full_context_fixture(None, card.tenant, card.user_id, auth_principal=proxy)
        root = integration_follow_up_call_id(card.request_id)

        async def mint(**changes):
            return await _mint_oauth_continuation_authority(
                **{
                    "request_id": card.request_id,
                    "conversation_id": card.conversation_id,
                    "root_call_id": root,
                    **changes,
                }
            )

        assert await mint() is not None
        # A delayed outbox delivery must remain authorized after the next OAuth start prunes expired flows.
        async with card.db.async_session_factory() as session, session.begin():
            deleted = await session.execute(
                sa.text("DELETE FROM oauth_flow_states WHERE expires_at < :now"), {"now": utc_now_aware()}
            )
            assert deleted.rowcount == 1
        authority = await mint()
        assert authority is not None
        context = RuntimeContext(memory_enabled=False, interactive_client=True, oauth_continuation_authority=authority)
        runtime = build_tool_runtime_context(
            call_id="continuation-call",
            root_call_id=root,
            conversation_id=card.conversation_id,
            agent_id=card.agent_id,
            tenant_id=card.tenant,
            user_id=card.user_id,
            request_context=context,
        )
        assert not runtime.client.interactive
        server = await McpService.get_server(server_id)
        resolved = await resolve_mcp_server_credentials(server=server, runtime=runtime, supports_async=False)
        assert resolved.headers == {"Authorization": "Bearer synthetic-continuation-token"}
        assert context.copy().oauth_continuation_authority is authority
        assert "oauth_continuation_authority" not in context.to_payload()
        assert RuntimeContext.from_payload(context.to_payload()).oauth_continuation_authority is None
        assert (
            ToolRuntimeSnapshot.from_payload(ToolRuntimeSnapshot.from_request_context(context).to_payload())
            .to_request_context()
            .oauth_continuation_authority
            is None
        )
        with pytest.raises(ValueError, match="Unexpected runtime context fields"):
            RuntimeContext.from_payload({"memory_enabled": False, "oauth_continuation_authority": {}})
        invalid = [
            replace(runtime, oauth_continuation_authority=None),
            replace(runtime, identity=replace(runtime.identity, user_id="wrong-user")),
            replace(runtime, identity=replace(runtime.identity, agent_id="wrong-agent")),
            replace(runtime, identity=replace(runtime.identity, tenant_id="wrong-tenant")),
            replace(runtime, conversation=replace(runtime.conversation, conversation_id="wrong-conversation")),
            replace(runtime, execution=replace(runtime.execution, root_call_id="wrong-root")),
            replace(runtime, client=replace(runtime.client, automated=True)),
            replace(runtime, client=replace(runtime.client, goal_unattended=True)),
            replace(runtime, oauth_continuation_authority=replace(authority, server_id=str(uuid4()))),
            replace(runtime, oauth_continuation_authority=replace(authority, grant_id=str(uuid4()))),
        ]
        for denied in invalid:
            with pytest.raises(_McpAuthRequiredError):
                await resolve_mcp_server_credentials(server=server, runtime=denied, supports_async=False)
        with pytest.raises(_McpAuthRequiredError):
            await resolve_mcp_server_credentials(server=server, runtime=runtime, supports_async=True)
        assert not authority.permits_credential(replace(credential, status="disabled"))
        assert await mint(root_call_id="wrong-root") is None
        assert await mint(conversation_id="wrong-conversation") is None
        # Different signed identity cannot mint the existing member's request authority.
        from tests.fixtures.principals import authenticated_principal_fixture

        other = authenticated_principal_fixture(user_id="other-continuation-member", tenant_name=card.tenant)
        other = build_internal_proxy_principal(tenant_id=card.tenant, user_id=other.user_id)
        set_full_context_fixture(None, card.tenant, other.user_id, auth_principal=other)
        assert await mint() is None
        set_full_context_fixture(None, card.tenant, card.user_id, auth_principal=proxy)
        for statement in [
            "UPDATE integration_action_requests SET dismissed_at=now() WHERE id=:id",
            "UPDATE mcp_credentials SET status='disabled' WHERE server_id=:server",
        ]:
            async with card.db.async_session_factory() as session, session.begin():
                await session.execute(
                    sa.text(statement), {"id": parse_action_request_id(card.request_id), "server": server_id}
                )
            assert await mint() is None
            if "mcp_credentials" in statement:
                with pytest.raises(_McpAuthRequiredError):
                    await resolve_mcp_server_credentials(
                        server=server,
                        runtime=replace(runtime, mcp_runtime_cache=McpRuntimeCache()),
                        supports_async=False,
                    )
            async with card.db.async_session_factory() as session, session.begin():
                await session.execute(
                    sa.text("UPDATE integration_action_requests SET dismissed_at=NULL WHERE id=:id"),
                    {"id": parse_action_request_id(card.request_id)},
                )
    finally:
        get_encryption_service.cache_clear()
