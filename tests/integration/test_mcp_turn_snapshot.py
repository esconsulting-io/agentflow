"""A turn authorizes exact tool digests with constant reads and never shares another run's secrets."""

import asyncio
from dataclasses import replace
from uuid import uuid4

import pytest
from sqlalchemy import event

from agentflow_core.catalog_authoring.agent_catalog_store import AgentCatalogStore
from agentflow_core.database.connection import get_database
from agentflow_core.execution.runtime_context import RuntimeContext
from agentflow_core.mcp.client import DiscoveredMcpTool, McpDiscoveryResult
from agentflow_core.mcp.service import McpService
from agentflow_core.mcp_contract import McpToolConfiguration
from agentflow_core.tools.mcp_runtime import McpTool, _McpAuthRequiredError, resolve_mcp_server_credentials
from agentflow_core.tools.runtime_context import build_tool_runtime_context
from agentflow_core.utils.encryption import get_encryption_service
from tests.fixtures.principals import canonical_test_user_id

pytestmark = [
    pytest.mark.integration,
    pytest.mark.database,
    pytest.mark.asyncio,
    pytest.mark.usefixtures("processing_tenant"),
]


@pytest.mark.protected_behavior("security-0410")
async def test_turn_snapshot_is_constant_query_digest_fenced_and_run_user_isolated(monkeypatch, processing_tenant):
    monkeypatch.setenv("ENCRYPTION_KEY", "0" * 64)
    get_encryption_service.cache_clear()
    user = canonical_test_user_id(f"turn-{uuid4().hex}")
    server = await McpService.create_server(
        name=f"turn_{uuid4().hex[:10]}",
        display_name="Turn snapshot",
        endpoint_url="https://turn.example.com/mcp",
        auth_type="oauth",
    )
    config = McpToolConfiguration(
        server_id=server.id,
        remote_tool_name="read",
        input_schema={"type": "object"},
        output_schema=None,
        tool_digest="a" * 64,
        catalog_status="active",
    )
    tool = McpTool(name="snapshot_read", description="Read", mcp_config=config, require_approval=False)
    try:
        credential = await McpService.upsert_credential(
            server_id=server.id,
            credential_scope="user",
            user_id=user,
            auth_type="oauth",
            payload={"tokens": {"access_token": "snapshot-secret", "token_type": "Bearer"}},
        )
        discovery = McpDiscoveryResult(
            server_name="snapshot",
            server_version="1",
            protocol_version="2025-11-25",
            catalog_digest="b" * 64,
            tools=[
                DiscoveredMcpTool(
                    remote_tool_name="read",
                    title="Read",
                    description="Read",
                    input_schema={"type": "object"},
                    output_schema=None,
                    digest="a" * 64,
                )
            ],
        )
        await McpService.replace_user_tool_access(
            server_id=server.id, user_id=user, credential_grant_id=credential.oauth_grant_id, discovery=discovery
        )
        for rejected_config, grant_id in (
            (replace(config, server_id=str(uuid4())), credential.oauth_grant_id),
            (replace(config, remote_tool_name="another_remote_tool"), credential.oauth_grant_id),
            (config, str(uuid4())),
        ):
            rejected_tool = McpTool(
                name="rejected", description="Wrong authority", mcp_config=rejected_config, require_approval=False
            )
            assert not await McpService.user_can_access_tool(rejected_tool, user_id=user, credential_grant_id=grant_id)
        db = await get_database()
        counts = []
        for calls in (1, 20):
            request = RuntimeContext(memory_enabled=False, interactive_client=True)
            runtimes = [
                build_tool_runtime_context(
                    call_id=f"call-{i}",
                    root_call_id=f"root-{calls}",
                    tenant_id=processing_tenant,
                    user_id=user,
                    request_context=request,
                )
                for i in range(calls)
            ]
            statements = []

            def record(_conn, _cursor, statement, _parameters, _context, _many, statements=statements):
                statements.append(statement)

            event.listen(db.engine.sync_engine, "before_cursor_execute", record)
            try:

                async def resolve(runtime):
                    loaded = await tool._resolve_server(runtime=runtime)
                    return await resolve_mcp_server_credentials(
                        server=loaded, runtime=runtime, supports_async=False, tool=tool
                    )

                results = await asyncio.gather(*(resolve(runtime) for runtime in runtimes))
                assert [result.headers for result in results] == [{"Authorization": "Bearer snapshot-secret"}] * calls
                counts.append(len(statements))
            finally:
                event.remove(db.engine.sync_engine, "before_cursor_execute", record)
            forbidden = McpTool(
                name="changed",
                description="Changed",
                mcp_config=replace(config, tool_digest="c" * 64),
                require_approval=False,
            )
            with pytest.raises(_McpAuthRequiredError) as rejected:
                await resolve_mcp_server_credentials(
                    server=server, runtime=runtimes[0], supports_async=False, tool=forbidden
                )
            assert rejected.value.error_type == "MCP_TOOL_NOT_AVAILABLE"
            other = replace(
                runtimes[0], identity=replace(runtimes[0].identity, user_id=canonical_test_user_id("other-turn-user"))
            )
            with pytest.raises(_McpAuthRequiredError):
                await resolve_mcp_server_credentials(server=server, runtime=other, supports_async=False, tool=tool)
            assert "mcp_runtime_cache" not in request.to_payload()
        assert counts == [3, 3]
    finally:
        await McpService.delete_server(server.id)
        get_encryption_service.cache_clear()


@pytest.mark.parametrize("mutation", ["disconnect", "grant_replacement", "projection_revoked", "server_disabled"])
async def test_dispatch_guard_fences_cached_authorization_before_remote_execution(
    monkeypatch, owned_agent_runtime, mutation
):
    """A provider may still accept an old token: local revocation must prevent the second wire call."""
    from agentflow_core.bootstrap.tenant_tools import create_tenant_tool_state
    from agentflow_core.catalog.execution_guard import execution_guard
    from agentflow_core.tools.discovery import import_tool_modules
    from agentflow_core.tools.tool_service import ToolService, tool_runtime_from_data
    from tests.fixtures.mcp_wire import SCHEMA, wire

    monkeypatch.setenv("ENCRYPTION_KEY", "0" * 64)
    get_encryption_service.cache_clear()
    identity = owned_agent_runtime.identity
    import_tool_modules()
    await create_tenant_tool_state().sync_system_tools_to_db(await get_database())
    server = await McpService.create_server(
        name=f"revoke_{uuid4().hex[:10]}",
        display_name="Revocation fixture",
        endpoint_url="https://wire.example/mcp",
        auth_type="oauth",
    )
    try:
        async with wire(monkeypatch) as (client, calls, requests):
            discovery = await client.discover(server.endpoint_url)
            remote = discovery.tools[0]
            imported = await ToolService.create_mcp_tool(
                user_id=identity.user_id,
                name=f"mcp_{server.name}_read",
                description="Read",
                require_approval=False,
                mcp_config={
                    "server_id": server.id,
                    "remote_tool_name": "read",
                    "input_schema": SCHEMA,
                    "output_schema": None,
                    "tool_digest": remote.digest,
                    "catalog_status": "active",
                },
            )
            db = await get_database()
            await ToolService.set_tool_available(imported.id, True)
            await AgentCatalogStore(db).assign_tool_to_agent(identity.agent_id, imported.id)
            tool = tool_runtime_from_data(imported)
            credential = await McpService.upsert_credential(
                server_id=server.id,
                credential_scope="user",
                user_id=identity.user_id,
                auth_type="oauth",
                payload={"tokens": {"access_token": "still-accepted-old-token", "token_type": "Bearer"}},
            )
            await McpService.replace_user_tool_access(
                server_id=server.id,
                user_id=identity.user_id,
                credential_grant_id=credential.oauth_grant_id,
                discovery=discovery,
            )
            runtime = build_tool_runtime_context(
                call_id=f"call-{uuid4().hex}",
                root_call_id=f"root-{uuid4().hex}",
                agent_id=identity.agent_id,
                tenant_id=identity.tenant_id,
                user_id=identity.user_id,
                request_context=RuntimeContext(memory_enabled=False, interactive_client=True),
            )

            async def dispatch():
                async with execution_guard(agent_id=identity.agent_id, tool_names=[tool.name], mcp_runtime=runtime):
                    return await tool.request_server(
                        lambda client, server, headers: client.call_tool(
                            server.endpoint_url,
                            remote_tool_name="read",
                            arguments={"account": "a"},
                            approved_input_schema=SCHEMA,
                            headers=headers,
                        ),
                        runtime=runtime,
                        execution_timeout=10,
                    )

            await dispatch()
            assert len(calls) == 1
            if mutation == "disconnect":
                statements = []

                def observe(_conn, _cursor, statement, _parameters, _context, _many):
                    statements.append(statement)

                event.listen(db.engine.sync_engine, "before_cursor_execute", observe)
                try:
                    for _ in range(20):
                        async with execution_guard(
                            agent_id=identity.agent_id, tool_names=[tool.name], mcp_runtime=runtime
                        ):
                            loaded = await tool._resolve_server(runtime=runtime)
                            await resolve_mcp_server_credentials(
                                server=loaded, runtime=runtime, supports_async=False, tool=tool
                            )
                finally:
                    event.remove(db.engine.sync_engine, "before_cursor_execute", observe)
                # Each dispatch already owns lock + authority queries. Fresh authorization adds no round trip;
                # server/credential/projection reads remain the three shared snapshot reads, not twenty copies.
                assert len(statements) == 40
                assert sum("mcp_authorization_generation" in statement for statement in statements) == 20
            if mutation == "disconnect":
                await McpService.delete_credential(server_id=server.id, credential_id=credential.id)
            elif mutation == "grant_replacement":
                await McpService.upsert_credential(
                    server_id=server.id,
                    credential_scope="user",
                    user_id=identity.user_id,
                    auth_type="oauth",
                    payload={"tokens": {"access_token": "replacement-unprojected", "token_type": "Bearer"}},
                )
            elif mutation == "projection_revoked":
                await McpService.replace_user_tool_access(
                    server_id=server.id,
                    user_id=identity.user_id,
                    credential_grant_id=credential.oauth_grant_id,
                    discovery=replace(discovery, tools=[]),
                )
            else:
                await McpService.update_server(server.id, available=False)
            # Expected domain rejection, never a network outage or a local adapter failure.
            from agentflow_core.tools.mcp_runtime import McpServerRequestError

            with pytest.raises((McpServerRequestError, _McpAuthRequiredError)):
                await dispatch()
            assert len(calls) == 1
            assert sum(payload.get("method") == "tools/call" for _, payload in requests) == 1
    finally:
        await McpService.delete_server(server.id)
        get_encryption_service.cache_clear()
