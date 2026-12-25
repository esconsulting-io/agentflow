"""A scoped mode save must make admin controls usable before the first paid call."""

import asyncio
from datetime import datetime, timezone
from decimal import Decimal
import importlib
from types import SimpleNamespace
import uuid

from alembic.migration import MigrationContext
from alembic.operations import Operations
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
import pytest
import sqlalchemy as sa

from agentflow_core.app.endpoints import admin_scopes, budget
from agentflow_core.budget import funder_runtime
from agentflow_core.budget.contributions import (
    ScopedBudgetFundingDefinition,
    register_budget_primary_context_provider,
    register_scoped_budget_definition_validator,
    register_scoped_budget_funding_resolver,
    restore_budget_contributions,
    snapshot_budget_contributions,
)
from agentflow_core.budget.errors import BudgetLimitReached
from agentflow_core.budget.funder_delivery import deliver_funder_events
from agentflow_core.budget.funder_first_use import ensure_runtime_fence
from agentflow_core.config import settings as config
from agentflow_core.database.migration_models import ScopedConfigOverrideModel
from agentflow_core.llm.providers import litellm_transport
from agentflow_core.plugins.budget_context import BudgetContext, BudgetSubject
from agentflow_core.plugins.contracts import ScopeOption, ScopePath, ScopeRef
from agentflow_core.scoping.scoped_config_override_service import ScopedConfigOverrideService
from agentflow_core.usage_contracts.canonical_json import canonical_json_digest
from tests.fixtures.principals import authenticated_principal_fixture
from tests.integration.test_durable_attempt_evidence import record
from tests.integration.test_funder_first_use import dispatch
from tests.integration.test_funder_recovery import recovery_stack

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


@pytest.mark.parametrize("competing_chat", [False, True])
@pytest.mark.parametrize("saved_cap", [None, "2"])
async def test_mode_save_refresh_and_chat_preserve_each_funders_money(monkeypatch, saved_cap, competing_chat):
    snapshot = snapshot_budget_contributions()
    monkeypatch.setattr(config.settings, "ENVIRONMENT", "test")
    monkeypatch.setattr(litellm_transport.litellm, "token_counter", lambda **_: 1000)
    try:
        async with recovery_stack(monkeypatch) as (sessions, database, _, _, authority):
            monkeypatch.setattr(funder_runtime.funder_runtime, "authority", authority)
            async with database.begin() as conn:
                await conn.run_sync(lambda sync: ScopedConfigOverrideModel.__table__.create(sync))

                def upgrade(sync):
                    with Operations.context(MigrationContext.configure(sync)):
                        importlib.import_module("agentflow_core.migrations.versions.0214_budget_change_audit").upgrade()

                await conn.run_sync(upgrade)

            async def get_database():
                return SimpleNamespace(async_session_factory=sessions)

            service = ScopedConfigOverrideService(get_database)
            owner = ScopeRef(provider="fabrikam", scope_type="account", scope_id=uuid.uuid4().hex)
            account = BudgetSubject(provider=owner.provider, subject_type=owner.scope_type, subject_id=owner.scope_id)
            pool = BudgetSubject(provider=owner.provider, subject_type="pool", subject_id=uuid.uuid4().hex)
            path = ScopePath(segments=(ScopeOption(ref=owner, display_name="Account"),))

            # This test provider owns its mode semantics; core sees only the extension contract.
            async def resolve(*, principal, tenant_name, scope_path):
                assert scope_path == path
                saved = await service.get_override(
                    provider=owner.provider, scope_type=owner.scope_type, scope_id=owner.scope_id
                )
                document = saved.override_document.get("budget", {}) if saved else {}
                independent = document.get("mode") == "independent"
                cap = document.get("cap") if independent else None
                return BudgetContext(
                    provider=owner.provider,
                    funder_subject=account if independent else pool,
                    attribution_subject=account,
                    enabled_guardrail_kinds=(),
                    override_path=(owner,) if independent else (),
                    allowance_override_usd=Decimal(cap) if cap is not None else None,
                    allowance_override_scope=owner if cap is not None else None,
                    allowance_source_version=canonical_json_digest(document) if cap is not None else None,
                )

            register_budget_primary_context_provider(resolve)
            register_scoped_budget_definition_validator(owner.provider, lambda **_: None)
            register_scoped_budget_funding_resolver(
                owner.provider,
                lambda *, document, **_: ScopedBudgetFundingDefinition(
                    (account,),
                    "default",
                    Decimal(document["cap"]) if "cap" in document else None,
                ),
            )
            principal = authenticated_principal_fixture(
                user_id="qa-admin", tenant_name="budget-disposable", token_scopes=["agentflow:admin"]
            )

            async def context():
                return await resolve(principal=None, tenant_name=principal.tenant_name, scope_path=path)

            async def budget_principal():
                return principal.model_copy(update={"runtime_budget_context": await context()})

            async def resolve_scope_path(*, principal, scope):
                assert scope == owner
                return path

            async def revoke(*_args, **_kwargs):
                return None

            # The test provider is the configured scope resolver; tenant mapping stays built in.
            monkeypatch.setattr(admin_scopes.config_settings, "AGENTFLOW_SCOPE_RESOLVER_PROVIDER", owner.provider)
            monkeypatch.setattr(admin_scopes.config_settings, "AGENTFLOW_TENANT_MAPPING_PROVIDER", "default")
            monkeypatch.setattr(
                admin_scopes.plugin_registry,
                "get_scope_resolver",
                lambda _provider_id: SimpleNamespace(resolve_scope_path=resolve_scope_path),
            )
            monkeypatch.setattr(
                "agentflow_core.scoping.scoped_config_override_service.revoke_runtime_snapshots_for_scope_in_session",
                revoke,
            )
            app = FastAPI()
            app.include_router(admin_scopes.router)
            app.include_router(budget.router)
            app.dependency_overrides[admin_scopes._require_scope_admin] = lambda: principal
            # Scope-override writes authenticate through get_current_principal and the TENANT_ADMIN policy.
            app.dependency_overrides[admin_scopes.get_current_principal] = lambda: principal
            app.dependency_overrides[admin_scopes.get_scoped_config_override_service] = lambda: service
            app.dependency_overrides[budget.resolve_scoped_budget_principal] = budget_principal
            shared_context = await context()
            shared = await ensure_runtime_fence(
                sessions, authority, context=shared_context, instant=datetime.now(timezone.utc)
            )
            await record(await dispatch(shared_context))
            await deliver_funder_events(sessions, authority, tenant_id=principal.tenant_name)
            assert (await authority.read(shared)).settled_usd == Decimal("0.25")
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://qa") as client:
                version = 0

                async def save(fields):
                    nonlocal version
                    response = await client.patch(
                        "/admin/scopes/overrides/budget",
                        json={
                            "provider_id": owner.provider,
                            "scope_type": owner.scope_type,
                            "scope_id": owner.scope_id,
                            "fields": fields,
                            "expected_lock_version": version,
                        },
                    )
                    assert response.status_code == 200, response.text
                    version = response.json()["lock_version"]

                await save({"mode": "independent", **({"cap": saved_cap} if saved_cap else {})})
                absent = await client.get("/admin/budget")
                assert absent.status_code == 503
                assert absent.headers["x-budget-authority-status"] == "not_enrolled"
                independent_context = await context()
                operations = [client.post("/admin/budget/prepare") for _ in range(3)]
                if competing_chat:
                    operations.append(dispatch(independent_context))
                prepared = await asyncio.gather(*operations)
                attempt = prepared.pop() if competing_chat else None
                assert all(response.status_code == 200 for response in prepared), [
                    response.text for response in prepared
                ]
                refreshed = prepared[0]
                assert refreshed.status_code == 200, refreshed.text
                assert refreshed.json()["primary_budget"]["effective_cap_usd"] == (2 if saved_cap else 1000)
                independent_context = await context()
                independent = await funder_runtime.load_runtime_fence(
                    sessions, context=independent_context, instant=datetime.now(timezone.utc)
                )
                assert (await authority.read(independent)).settled_usd == 0
                await record(attempt if attempt is not None else await dispatch(independent_context))
                await deliver_funder_events(sessions, authority, tenant_id=principal.tenant_name)
                assert (await authority.read(independent)).settled_usd == Decimal("0.25")
                await save({"mode": "inherit"})
                assert (await context()).funder_subject == pool
                await save({"mode": "independent"})
                await save({"mode": "independent"})  # idempotent save retry
                retried = await client.post("/admin/budget/prepare")
                assert retried.status_code == 200, retried.text
                repeated = await funder_runtime.load_runtime_fence(
                    sessions, context=await context(), instant=datetime.now(timezone.utc)
                )
                assert repeated == independent
                assert (await authority.read(repeated)).settled_usd == Decimal("0.25")
                assert (await authority.read(shared)).settled_usd == Decimal("0.25")
                assert (await authority.read(repeated)).reserved_usd == 0
                assert await deliver_funder_events(sessions, authority, tenant_id=principal.tenant_name) == 0
                await save({"cap": "0.10"})
                refreshed = await client.post("/admin/budget/prepare")
                assert refreshed.status_code == 200, refreshed.text
                assert refreshed.json()["primary_budget"]["over_limit"] is True
                with pytest.raises(BudgetLimitReached):
                    await dispatch(await context())
                latest = await funder_runtime.load_runtime_fence(
                    sessions, context=await context(), instant=datetime.now(timezone.utc)
                )
                state = await authority.read(latest)
                assert state.settled_usd == Decimal("0.25")
                assert state.reserved_usd == 0
                assert (await authority.read(shared)).settled_usd == Decimal("0.25")
                async with sessions() as session:
                    captured = (
                        await session.execute(
                            sa.text(
                                "SELECT budget_subject_key, attribution_subject_key, phase "
                                "FROM provider_attempt_evidence"
                            )
                        )
                    ).all()
                assert sum(row.budget_subject_key == shared.subject_key for row in captured) == 1
                assert (
                    sum(
                        row.budget_subject_key == independent.subject_key and row.phase == "settled" for row in captured
                    )
                    == 1
                )
                assert sum(row.phase == "rejected" for row in captured) == 1
                assert len({row.attribution_subject_key for row in captured}) == 1
    finally:
        restore_budget_contributions(snapshot)


@pytest.mark.parametrize("failure", ["dirty", "rebuilding", "missing_redis"])
async def test_admin_preparation_never_zeroes_an_unhealthy_existing_authority(monkeypatch, failure):
    monkeypatch.setattr(config.settings, "ENVIRONMENT", "test")
    async with recovery_stack(monkeypatch) as (sessions, _, context, fence, authority):
        monkeypatch.setattr(funder_runtime.funder_runtime, "authority", authority)
        principal = authenticated_principal_fixture(
            user_id="qa-admin",
            tenant_name="budget-disposable",
            token_scopes=["agentflow:admin"],
            runtime_budget_context=context,
        )
        app = FastAPI()
        app.include_router(budget.router)
        app.dependency_overrides[budget.resolve_scoped_budget_principal] = lambda: principal
        if failure == "missing_redis":
            await authority.redis.delete(fence.state_key)
        else:
            async with sessions() as session:
                await session.execute(
                    sa.text("UPDATE funder_authorities SET opening_revision=:revision, status=:status"),
                    {"revision": int(failure == "dirty"), "status": "rebuilding"},
                )
                await session.commit()
        async with sessions() as session:
            before = (await session.execute(sa.text("SELECT * FROM funder_authorities"))).mappings().all()
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://qa") as client:
            response = await client.post("/admin/budget/prepare")
            assert response.status_code == 503, response.text
        async with sessions() as session:
            assert (await session.execute(sa.text("SELECT * FROM funder_authorities"))).mappings().all() == before
        if failure == "missing_redis":
            assert not await authority.redis.exists(fence.state_key)
