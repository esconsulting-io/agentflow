"""A tenant can retire raw credentials only for the exact reviewed, successfully exercised saved sources."""

import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timezone
import importlib
import json
import os
import uuid

from alembic.migration import MigrationContext
from alembic.operations import Operations
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from agentflow_core.config.settings import settings
from agentflow_core.connections.workspace_keys import WorkspaceApiKey
from agentflow_core.context.tool_context import get_auth_principal, set_auth_principal
from agentflow_core.database.connection import get_current_tenant
from agentflow_core.database.migration_models import AdminAuditEvent, AgentTools, ToolDefinitionVersion, ToolModel
from agentflow_core.exceptions import ToolError
from agentflow_core.models.executable import EventType
from agentflow_core.models.tool_data import ToolData
from agentflow_core.tenant_scope import current_tenant_id
from agentflow_core.tools.runtime_context import build_tool_runtime_context
from agentflow_core.tools.sandbox import credential_policy as policy, host_bridge
from agentflow_core.tools.sandbox.credential_inventory import TOOL_INVENTORY_QUERY, inventory_rows
from agentflow_core.tools.sandbox.host_bridge import SandboxHostBridge
from agentflow_core.tools.sandbox.worker_pool import shutdown_sandbox_worker_pool
from agentflow_core.tools.tool_service import ToolService, tool_runtime_from_data
from tests.fixtures.principals import authenticated_principal_fixture

pytestmark = [pytest.mark.integration, pytest.mark.database]

RAW_SOURCE = """import { integration } from '@agentflow/sandbox';
export async function run() {
  const value=await integration.credential('perplexity'); return Boolean(value.api_key);
}"""
HOST_ONLY_SOURCE = "export async function run() { return 42; }"
CONFIG = {
    "sandbox_mode": "sugarbun",
    "export_name": "run",
    "param_names": [],
    "auth": "service",
    "supports_async": False,
    "execution_timeout": 10.0,
    "require_approval": False,
    "network_allowlist": [],
    "args_schema": {"type": "object", "properties": {}, "additionalProperties": False},
    "integration_dependencies": [{"integration_id": "perplexity", "mode": "required"}],
}


@asynccontextmanager
async def credential_stack(monkeypatch, *, pool_size=3):
    url = os.environ["DATABASE_URL"]
    if not any(host in url for host in ("@127.0.0.1:", "@localhost:")):
        raise RuntimeError("Credential cutover proof requires local disposable PostgreSQL")
    schema = "credential_" + uuid.uuid4().hex
    engine = create_async_engine(
        url, connect_args={"server_settings": {"search_path": schema}}, pool_size=pool_size, max_overflow=0
    )
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    legacy = ToolData(
        is_public=True,
        id=str(uuid.uuid4()),
        name="legacy_credential_tool",
        description="Fixture tool",
        function_code=RAW_SOURCE,
        configuration=dict(CONFIG),
        metadata={"version": 1},
    )
    async with engine.begin() as connection:
        await connection.execute(text(f'CREATE SCHEMA "{schema}"'))
        await connection.execute(text("CREATE TABLE agents(id varchar(255) PRIMARY KEY)"))
        for table in (
            ToolModel.__table__,
            AgentTools.__table__,
            ToolDefinitionVersion.__table__,
            AdminAuditEvent.__table__,
        ):
            await connection.run_sync(lambda sync, table=table: table.create(sync))
    async with sessions() as session, session.begin():
        await ToolService._insert_tool_row(session, legacy)
    async with engine.begin() as connection:

        def upgrade(sync):
            with Operations.context(MigrationContext.configure(sync)):
                importlib.import_module("agentflow_core.migrations.versions.0393_sandbox_credential_cutover").upgrade()

        await connection.run_sync(upgrade)
        tenant = await connection.scalar(text("SELECT current_database()"))

    @asynccontextmanager
    async def owned_write_scope(session):
        # The policy owns each of its transactions (``tenant_write_scope(None)``) on the fixture's pool.
        assert session is None
        async with sessions() as owned, owned.begin():
            yield owned

    monkeypatch.setattr(policy, "tenant_write_scope", owned_write_scope)
    principal = authenticated_principal_fixture(user_id="credential-proof-owner", tenant_name=tenant)
    before = get_auth_principal()
    token = current_tenant_id.set(tenant)
    set_auth_principal(principal)
    monkeypatch.setattr(settings, "SANDBOX_RAW_INTEGRATION_CREDENTIALS_ENABLED", True)
    monkeypatch.setattr(settings, "AGENTFLOW_TENANT_ROUTING_MODE", "context")
    try:
        yield sessions, tenant, legacy
    finally:
        set_auth_principal(before)
        current_tenant_id.reset(token)
        await shutdown_sandbox_worker_pool()
        async with engine.begin() as connection:
            await connection.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        await engine.dispose()


def runtime_receipt(tenant):
    receipt = {
        "contract_version": 1,
        "tenant": tenant,
        "observed_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "inventory_complete": True,
        "old_launch_paths_disabled": True,
        "old_inflight_executions": 0,
        "required_roles": ["local-fixture-worker"],
        "external_approval_reference": "local-fixture-only",
        "roles": [
            {
                "role": "local-fixture-worker",
                "runtime": "sugarbun",
                "source_sha": "a" * 40,
                "image_digest": "sha256:" + "b" * 64,
                "reader_capability": "sandbox_raw_credentials_v1",
                "running_tasks": ["local-fixture-task"],
                "pending_tasks": [],
                "old_tasks": [],
                "stopped_and_disabled": False,
            }
        ],
    }
    raw = json.dumps(receipt).encode()
    return {"runtime_rollout_raw": raw, "runtime_rollout_sha256": policy.sha256(raw.decode())}


async def reviewed_snapshot(sessions, tenant):
    async with sessions() as session:
        revision = await session.scalar(text("SELECT catalog_revision FROM sandbox_credential_policy"))
        rows = (await session.execute(text(TOOL_INVENTORY_QUERY))).mappings().all()
    inventory = {"tenant": tenant, "credential_catalog_revision": revision, **await inventory_rows(rows, tenant=tenant)}
    manifest = {
        "version": 1,
        "inventory_sha256": inventory["inventory_sha256"],
        "reviewed_by": "local-fixture-reviewer",
        "change_id": "local-fixture-change",
        "tools": [
            {
                "tool_id": tool["tool_id"],
                "source_sha256": tool["source_sha256"],
                "decision": "no_raw_access",
                "evidence": "Synthetic local workflow proof only",
            }
            for tool in inventory["tools"]
        ],
    }
    return {"tenant": tenant, "inventory": inventory, "manifest": manifest, **runtime_receipt(tenant)}


def _workspace_key() -> WorkspaceApiKey:
    """The tenant's Perplexity key as the workspace key store resolves it."""
    return WorkspaceApiKey(
        provider_id="perplexity",
        connection_id="00000000-0000-4000-8000-000000000001",
        source="tenant",
        fields={"api_key": "synthetic-fixture-key"},
    )


async def execute_saved(sessions, tool_id, tenant):
    async with sessions() as session:
        saved = await ToolService.get_tool(tool_id, session=session)
    tool = tool_runtime_from_data(saved)
    runtime = build_tool_runtime_context(call_id="workflow_" + uuid.uuid4().hex, tenant_id=tenant)
    events = [event async for event in tool.run(input={}, runtime=runtime, stream=False)]
    errors = [event.content for event in events if event.type == EventType.ERROR]
    return events[-1].content.get("result"), errors


async def test_current_legacy_workflow_and_source_changes_gate_atomic_tenant_retirement(monkeypatch, tmp_path, capsys):
    from unittest.mock import AsyncMock

    async with credential_stack(monkeypatch) as (sessions, tenant, legacy):
        credentials = AsyncMock(return_value=_workspace_key())
        monkeypatch.setattr(host_bridge, "resolve_tenant_workspace_api_key", credentials)
        wrong_tenant = SandboxHostBridge.from_tool_configuration(
            legacy.name,
            legacy.configuration,
            tenant_id="wrong-tenant",
            source_identity=policy.SandboxSourceIdentity.capture(
                legacy.id, legacy.function_code, legacy.configuration, legacy.metadata
            ),
        )
        with pytest.raises(ToolError) as wrong_scope:
            await wrong_tenant.handle_async("integration.credential", {"integration_id": "perplexity"})
        assert wrong_scope.value.error_type == "SANDBOX_TENANT_CONTEXT_MISMATCH"
        credentials.assert_not_awaited()
        principal = get_auth_principal()
        set_auth_principal(None)
        try:
            with pytest.raises(ToolError) as wrong_database:
                await wrong_tenant.handle_async("integration.credential", {"integration_id": "perplexity"})
            assert wrong_database.value.error_type == "SANDBOX_TENANT_CONTEXT_MISMATCH"
        finally:
            set_auth_principal(principal)
        credentials.assert_not_awaited()
        new = ToolData(
            is_public=True,
            id=str(uuid.uuid4()),
            name="new_credential_tool",
            description="New",
            function_code=RAW_SOURCE,
            configuration=dict(CONFIG),
            metadata={"version": 1},
        )
        async with sessions() as session, session.begin():
            await ToolService._insert_tool_row(session, new)
        result, errors = await execute_saved(sessions, legacy.id, tenant)
        assert not errors and result is True
        assert credentials.await_count == 1
        _, errors = await execute_saved(sessions, new.id, tenant)
        assert errors and "retired" in str(errors)
        assert credentials.await_count == 1
        before = await reviewed_snapshot(sessions, tenant)
        with pytest.raises(ValueError, match="no raw credential use"):
            await policy.retire_tenant_raw_credentials(**before)
        old_identity = policy.SandboxSourceIdentity.capture(
            legacy.id, legacy.function_code, legacy.configuration, legacy.metadata
        )
        async with sessions() as session, session.begin():
            migrated = await ToolService.update_tool(legacy.id, function_code=HOST_ONLY_SOURCE, session=session)
        with pytest.raises(ToolError) as stale:
            async with policy.raw_credential_admission(
                old_identity, tenant_id=tenant, tool_name=legacy.name, runtime="sugarbun"
            ):
                pass
        assert stale.value.error_type == "SANDBOX_SOURCE_REVISION_CHANGED"
        with pytest.raises(ValueError, match="changed after inventory"):
            await policy.retire_tenant_raw_credentials(**before)
        current = await reviewed_snapshot(sessions, tenant)
        with pytest.raises(ValueError, match="successful current workflow"):
            await policy.retire_tenant_raw_credentials(**current)
        result, errors = await execute_saved(sessions, legacy.id, tenant)
        assert not errors and result == 42
        current = await reviewed_snapshot(sessions, tenant)
        # An attested additional serving runtime needs its own current successful workflow proof.
        # Proofs so far ran on SugarBun; a receipt attesting a Deno worker still serving has none of its own.
        deno_receipt = json.loads(current["runtime_rollout_raw"])
        deno_receipt["roles"][0]["runtime"] = "deno"
        deno_raw = json.dumps(deno_receipt).encode()
        with pytest.raises(ValueError, match="missing for a serving sandbox runtime"):
            await policy.retire_tenant_raw_credentials(
                **{
                    **current,
                    "runtime_rollout_raw": deno_raw,
                    "runtime_rollout_sha256": policy.sha256(deno_raw.decode()),
                }
            )
        with pytest.raises(ValueError, match="digest"):
            await policy.retire_tenant_raw_credentials(**{**current, "runtime_rollout_sha256": "0" * 64})
        malformed = json.loads(current["runtime_rollout_raw"])
        malformed["inventory_complete"] = 1
        malformed_raw = json.dumps(malformed).encode()
        with pytest.raises(ValueError, match="schema"):
            await policy.retire_tenant_raw_credentials(
                **{
                    **current,
                    "runtime_rollout_raw": malformed_raw,
                    "runtime_rollout_sha256": policy.sha256(malformed_raw.decode()),
                }
            )
        audit = policy.record_audit_event_in_session
        monkeypatch.setattr(
            policy, "record_audit_event_in_session", AsyncMock(side_effect=RuntimeError("Audit unavailable"))
        )
        with pytest.raises(RuntimeError, match="Audit unavailable"):
            await policy.retire_tenant_raw_credentials(**current)
        async with sessions() as session:
            assert await session.scalar(text("SELECT retired_at FROM sandbox_credential_policy")) is None
            assert await session.scalar(text("SELECT count(*) FROM admin_audit_events")) == 0
        monkeypatch.setattr(policy, "record_audit_event_in_session", audit)
        import sys

        from agentflow_core.scripts import sandbox_credential_inventory as command

        # Route only the inventory's connection into this owned schema; activation still rechecks real SQL state.
        async def owned_inventory(requested_tenant, *, read_module_blobs):
            assert requested_tenant == tenant and read_module_blobs is True
            return (await reviewed_snapshot(sessions, tenant))["inventory"]

        review_file, rollout_file = tmp_path / "review.json", tmp_path / "rollout.json"
        review_file.write_text(json.dumps(current["manifest"]))
        rollout_file.write_bytes(current["runtime_rollout_raw"])
        monkeypatch.setattr(command, "inventory_tenant", owned_inventory)
        monkeypatch.setattr(
            sys,
            "argv",
            [
                "sandbox_credential_inventory",
                "--tenant",
                tenant,
                "--read-module-blobs",
                "--review-manifest",
                str(review_file),
                "--runtime-rollout-receipt",
                str(rollout_file),
                "--runtime-rollout-sha256",
                current["runtime_rollout_sha256"],
                "--retire-raw-credentials",
            ],
        )
        assert await command._main() == 0
        operator_report = json.loads(capsys.readouterr().out)
        retired = operator_report["tenants"][0]["cutover"]
        assert retired["retired"] is True
        assert "synthetic-fixture-key" not in json.dumps(operator_report)
        assert (await policy.retire_tenant_raw_credentials(**current))["already_retired"] is True
        identity = policy.SandboxSourceIdentity.capture(
            migrated.id, migrated.function_code, migrated.configuration, migrated.metadata
        )
        for runtime in ("deno", "sugarbun"):
            with pytest.raises(ToolError) as denied:
                async with policy.raw_credential_admission(
                    identity, tenant_id=tenant, tool_name=legacy.name, runtime=runtime
                ):
                    pass
            assert denied.value.error_type == "INTEGRATION_RAW_CREDENTIALS_RETIRED"
        async with sessions() as session:
            event = (await session.execute(text('SELECT "after" FROM admin_audit_events'))).scalar_one()
        assert event == retired
        assert "synthetic-fixture-key" not in json.dumps(event)
        result, errors = await execute_saved(sessions, legacy.id, tenant)
        assert not errors and result == 42


async def test_assignment_change_invalidates_review_and_cutover_serializes_later_source_updates(monkeypatch):
    async with credential_stack(monkeypatch) as (sessions, tenant, legacy):
        async with sessions() as session, session.begin():
            await ToolService.update_tool(legacy.id, function_code=HOST_ONLY_SOURCE, session=session)
        result, errors = await execute_saved(sessions, legacy.id, tenant)
        assert not errors and result == 42
        before = await reviewed_snapshot(sessions, tenant)
        async with sessions() as session, session.begin():
            await session.execute(text("INSERT INTO agents(id) VALUES('fixture-agent')"))
            await session.execute(
                text("INSERT INTO agent_tools(agent_id,tool_id) VALUES('fixture-agent',CAST(:id AS uuid))"),
                {"id": legacy.id},
            )
        with pytest.raises(ValueError, match="changed after inventory"):
            await policy.retire_tenant_raw_credentials(**before)
        current = await reviewed_snapshot(sessions, tenant)
        auditing, release = asyncio.Event(), asyncio.Event()
        audit = policy.record_audit_event_in_session

        async def paused_audit(*args, **kwargs):
            auditing.set()
            await release.wait()
            await audit(*args, **kwargs)

        monkeypatch.setattr(policy, "record_audit_event_in_session", paused_audit)
        cutover = asyncio.create_task(policy.retire_tenant_raw_credentials(**current))
        await asyncio.wait_for(auditing.wait(), timeout=3)

        async def update_source():
            async with sessions() as session, session.begin():
                return await ToolService.update_tool(legacy.id, description="Edited after retirement", session=session)

        update = asyncio.create_task(update_source())
        try:
            # Observe PostgreSQL's real lock wait, rather than relying on scheduler timing.
            async def wait_for_lock():
                while True:
                    async with sessions() as session:
                        waiting = await session.scalar(
                            text("""SELECT EXISTS(SELECT 1 FROM pg_stat_activity
                            WHERE pid<>pg_backend_pid() AND wait_event_type='Lock'
                            AND query LIKE '%UPDATE tools SET%')""")
                        )
                    if waiting:
                        return
                    await asyncio.sleep(0.01)

            await asyncio.wait_for(wait_for_lock(), timeout=3)
            assert not update.done()
            release.set()
            assert (await cutover)["retired"] is True
            updated = await update
            identity = policy.SandboxSourceIdentity.capture(
                updated.id, updated.function_code, updated.configuration, updated.metadata
            )
            with pytest.raises(ToolError) as denied:
                async with policy.raw_credential_admission(
                    identity, tenant_id=tenant, tool_name=legacy.name, runtime="sugarbun"
                ):
                    pass
            assert denied.value.error_type == "INTEGRATION_RAW_CREDENTIALS_RETIRED"
        finally:
            release.set()
            await asyncio.gather(cutover, update, return_exceptions=True)


async def test_retirement_during_lookup_denies_key_handoff_without_holding_the_only_database_connection(monkeypatch):
    async with credential_stack(monkeypatch, pool_size=1) as (sessions, tenant, legacy):
        entered, release = asyncio.Event(), asyncio.Event()

        async def lookup(tenant_id, *, provider_id):
            assert get_current_tenant() == tenant == tenant_id
            assert provider_id == "perplexity"
            # The actual credential resolver also needs the tenant pool; no admission may monopolize it.
            async with sessions() as session:
                assert await session.scalar(text("SELECT 1")) == 1
            entered.set()
            await release.wait()
            return _workspace_key()

        monkeypatch.setattr(host_bridge, "resolve_tenant_workspace_api_key", lookup)
        running = asyncio.create_task(execute_saved(sessions, legacy.id, tenant))
        try:
            await asyncio.wait_for(entered.wait(), timeout=2)
            async with sessions() as session, session.begin():
                await ToolService.update_tool(legacy.id, function_code=HOST_ONLY_SOURCE, session=session)
            result, errors = await execute_saved(sessions, legacy.id, tenant)
            assert not errors and result == 42
            current = await reviewed_snapshot(sessions, tenant)
            assert (await policy.retire_tenant_raw_credentials(**current))["retired"] is True
            release.set()
            result, errors = await asyncio.wait_for(running, timeout=3)
            assert result is None and errors and "retired" in str(errors)
            assert "synthetic-fixture-key" not in str(errors)
        finally:
            release.set()
            if not running.done():
                running.cancel()
            await asyncio.wait_for(asyncio.gather(running, return_exceptions=True), timeout=8)
