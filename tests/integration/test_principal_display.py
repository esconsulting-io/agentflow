"""Real scoped persistence through both Admin response contracts."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
import pytest
import sqlalchemy as sa

from app.endpoints import conversations, execution, usage
from app.middleware.auth0_middleware import get_current_principal
from framework.budget.context import BudgetContext, BudgetSubject
from framework.context.tool_context import set_auth_principal
from framework.conversation_visibility import ConversationReadVisibility
from framework.database.connection import get_database
from framework.database.migration_models import Conversation
from framework.extensions.budget_context import BudgetReportingEntitlement
from framework.identity.display import ProfileObservation, load_principal_displays, record_profiles
from framework.identity.display_backfill import backfill_profile_page
from framework.identity.principal import PrincipalRef
from framework.services.runtime_scope_policy_snapshot_service import canonical_scope_partition
from framework.services.runtime_session_service import _persist_runtime_snapshot
from tests.fixtures.principals import authenticated_principal_fixture

pytestmark = [pytest.mark.integration, pytest.mark.database]


async def test_authenticated_execution_records_the_verified_profile_after_tenant_binding(
    processing_tenant, monkeypatch
):
    path = [{"provider": "fabrikam", "scopeType": "account", "scopeId": str(uuid4())}]
    principal = authenticated_principal_fixture(
        user_id=str(uuid4()),
        tenant_name=processing_tenant,
        name="Verified Execution User",
        runtime_provider="fabrikam",
        runtime_scope_path=tuple(path),
    )
    monkeypatch.setattr(execution, "_load_user_settings", AsyncMock(return_value={}))
    agent = SimpleNamespace(name="Agent")
    agent.with_runtime_tool_catalog = AsyncMock(return_value=agent)
    monkeypatch.setattr(execution, "_load_authenticated_agent", AsyncMock(return_value=(agent, False)))
    try:
        await execution._init_authenticated_request(current_user=principal, credentials=None, agent_id="agent")
        db = await get_database()
        async with db.async_session_factory() as session:
            profiles = await load_principal_displays(
                session,
                tenant_name=processing_tenant,
                principal_ids=[principal.user_id],
                partition_keys=(canonical_scope_partition(processing_tenant, path),),
            )
        assert profiles[principal.user_id].display_name == "Verified Execution User"
        assert profiles[principal.user_id].source == "verified_auth"
    finally:
        set_auth_principal(None)


async def test_auth_observation_survives_session_cleanup_and_backfill_is_idempotent(processing_tenant):
    tenant = processing_tenant
    db = await get_database()
    identity = PrincipalRef(provider="fabrikam", issuer="bms", subject=str(uuid4()), kind="human")
    now = datetime.now(timezone.utc)
    context = {
        "scopePath": [],
        "principal": {
            "provider": identity.provider,
            "issuer": identity.issuer,
            "subject": identity.subject,
            "principalType": "user",
        },
    }
    budget = BudgetContext(
        provider="default",
        funder_subject=BudgetSubject(
            provider="default",
            subject_type="tenant",
            subject_id=tenant,
        ),
    )
    snapshot = await _persist_runtime_snapshot(
        tenant_name=tenant,
        principal_ref=identity,
        principal_type="user",
        provider="fabrikam",
        session_family=uuid4(),
        snapshot_document={"name": "Fresh Name", "runtime": context},
        scoped_context=context,
        budget_context=budget,
        expires_at=int((now + timedelta(minutes=5)).timestamp()),
        profile_observed_at=now,
    )
    partition = canonical_scope_partition(tenant, [])
    await _persist_runtime_snapshot(
        tenant_name=tenant,
        principal_ref=identity,
        principal_type="user",
        provider="fabrikam",
        session_family=snapshot.session_family,
        snapshot_document={"name": "Old Session Name", "runtime": context},
        scoped_context=context,
        budget_context=budget,
        expires_at=int((now + timedelta(minutes=10)).timestamp()),
    )
    historical_context = {**context, "principal": {**context["principal"], "displayName": "Stale Snapshot Name"}}
    await _persist_runtime_snapshot(
        tenant_name=tenant,
        principal_ref=identity,
        principal_type="user",
        provider="fabrikam",
        session_family=uuid4(),
        snapshot_document={"name": "Stale Snapshot Name", "runtime": historical_context},
        scoped_context=historical_context,
        budget_context=budget,
        expires_at=int((now + timedelta(minutes=5)).timestamp()),
    )
    async with db.async_session_factory() as session, session.begin():
        await session.execute(
            sa.text("DELETE FROM runtime_session_snapshots WHERE session_family=:family"),
            {"family": snapshot.session_family},
        )
        first, accepted = await backfill_profile_page(
            session, tenant_name=tenant, source="runtime_session_snapshots", limit=1
        )
        assert first is not None and accepted == 1
        assert await backfill_profile_page(
            session, tenant_name=tenant, source="runtime_session_snapshots", after=first
        ) == (
            None,
            0,
        )
        assert await backfill_profile_page(
            session, tenant_name=tenant, source="runtime_session_snapshots", limit=1
        ) == (
            first,
            1,
        )
        rows = await load_principal_displays(
            session, tenant_name=tenant, principal_ids=[identity.user_id], partition_keys=(partition,)
        )
        assert rows[identity.user_id].display_name == "Fresh Name"
        assert rows[identity.user_id].source == "verified_auth"


async def test_historical_backfill_does_not_treat_an_old_session_refresh_as_a_new_name(processing_tenant):
    tenant = processing_tenant
    db = await get_database()
    identity = PrincipalRef(provider="fabrikam", issuer="bms", subject=str(uuid4()), kind="human")
    budget = BudgetContext(
        provider="default", funder_subject=BudgetSubject(provider="default", subject_type="tenant", subject_id=tenant)
    )

    async def capture(family, name):
        context = {
            "scopePath": [],
            "principal": {
                "provider": identity.provider,
                "issuer": identity.issuer,
                "subject": identity.subject,
                "principalType": "user",
                "displayName": name,
            },
        }
        return await _persist_runtime_snapshot(
            tenant_name=tenant,
            principal_ref=identity,
            principal_type="user",
            provider="fabrikam",
            session_family=family,
            snapshot_document={"name": name, "runtime": context},
            scoped_context=context,
            budget_context=budget,
            expires_at=int((datetime.now(timezone.utc) + timedelta(minutes=5)).timestamp()),
        )

    old_family = uuid4()
    await capture(old_family, "Old Name")
    await capture(uuid4(), "New Name")
    await capture(old_family, "Old Name")
    async with db.async_session_factory() as session, session.begin():
        await backfill_profile_page(session, tenant_name=tenant, source="runtime_session_snapshots")
        profiles = await load_principal_displays(
            session,
            tenant_name=tenant,
            principal_ids=[identity.user_id],
            partition_keys=(canonical_scope_partition(tenant, []),),
        )
        assert profiles[identity.user_id].display_name == "New Name"
        assert profiles[identity.user_id].source == "historical_snapshot"


def observation(tenant, identity, partition, name, instant, source="verified_auth"):
    return ProfileObservation(
        tenant_name=tenant,
        principal_id=identity.user_id,
        scope_partition_key=partition,
        display_name=name,
        source=source,
        observed_at=instant,
    )


async def test_profiles_are_batched_scoped_and_cannot_be_rolled_back_by_old_sessions(processing_tenant):
    tenant = processing_tenant
    db = await get_database()
    a = canonical_scope_partition(tenant, [{"provider": "fabrikam", "scopeType": "account", "scopeId": "a"}])
    b = canonical_scope_partition(tenant, [{"provider": "fabrikam", "scopeType": "account", "scopeId": "b"}])
    identities = [
        PrincipalRef(provider="fabrikam", issuer="bms", subject=str(uuid4()), kind="human") for _ in range(100)
    ]
    now = datetime.now(timezone.utc)
    async with db.async_session_factory() as session, session.begin():
        await record_profiles(session, [observation(tenant, identity, a, "Same Name", now) for identity in identities])
        await record_profiles(
            session, [observation(tenant, identities[0], b, "Other Account", now + timedelta(days=1))]
        )
        await record_profiles(
            session,
            [
                observation(tenant, identities[0], a, "Old Name", now - timedelta(days=1)),
                observation(tenant, identities[0], a, "Stale Snapshot", now + timedelta(days=1), "historical_snapshot"),
            ],
        )
    statements = []

    def capture(_connection, _cursor, statement, *_args):
        statements.append(statement)

    sa.event.listen(db.engine.sync_engine, "before_cursor_execute", capture)
    try:
        async with db.async_session_factory() as session:
            for count in (1, 100):
                statements.clear()
                result = await load_principal_displays(
                    session,
                    tenant_name=tenant,
                    principal_ids=[item.user_id for item in identities[:count]],
                    partition_keys=(a,),
                )
                assert len(result) == count
                assert all(profile.display_name == "Same Name" for profile in result.values())
                assert len(statements) == 1
            other = await load_principal_displays(
                session, tenant_name=tenant, principal_ids=[identities[0].user_id], partition_keys=(b,)
            )
            assert other[identities[0].user_id].display_name == "Other Account"
            statements.clear()
            empty = await load_principal_displays(
                session, tenant_name=tenant, principal_ids=[identities[0].user_id], partition_keys=()
            )
            assert empty[identities[0].user_id].profile_status == "unknown"
            assert statements == []
            with pytest.raises(PermissionError, match="authenticated tenant"):
                await load_principal_displays(
                    session, tenant_name="other-tenant", principal_ids=[identities[0].user_id], partition_keys=None
                )
    finally:
        sa.event.remove(db.engine.sync_engine, "before_cursor_execute", capture)


async def test_conversations_and_usage_show_the_record_owner_not_the_admin(processing_tenant, monkeypatch):
    tenant = processing_tenant
    db = await get_database()
    path = [{"provider": "fabrikam", "scopeType": "account", "scopeId": str(uuid4())}]
    partition = canonical_scope_partition(tenant, path)
    other_partition = canonical_scope_partition(tenant, [{**path[0], "scopeId": str(uuid4())}])
    owner = PrincipalRef(provider="fabrikam", issuer="customer-bms", subject=str(uuid4()), kind="human")
    admin = authenticated_principal_fixture(
        user_id=str(uuid4()),
        tenant_name=tenant,
        name="Signed In Administrator",
        token_scopes=("agentflow:admin",),
        runtime_budget_context=BudgetContext(
            provider="fabrikam",
            funder_subject=BudgetSubject(
                provider="fabrikam",
                subject_type="account",
                subject_id=path[0]["scopeId"],
            ),
        ),
    )
    now = datetime.now(timezone.utc)
    conversation_id = str(uuid4())
    async with db.async_session_factory() as session, session.begin():
        session.add(
            Conversation(
                id=conversation_id,
                origin_type="user_chat",
                owner_user_id=owner.user_id,
                title="Customer conversation",
                scope_partition_key=partition,
            )
        )
        session.add(
            Conversation(
                id=str(uuid4()),
                origin_type="user_chat",
                owner_user_id=owner.user_id,
                title="Private sibling",
                scope_partition_key=other_partition,
            )
        )
        await record_profiles(
            session,
            [
                observation(tenant, owner, partition, "Customer Name", now),
                observation(tenant, owner, other_partition, "Private Sibling Name", now + timedelta(days=1)),
            ],
        )
    set_auth_principal(admin)

    async def visibility(*_args):
        return ConversationReadVisibility(tenant, (partition,))

    async def entitlement(*_args):
        return BudgetReportingEntitlement.for_attribution_subjects(
            (BudgetSubject(provider="fabrikam", subject_type="account", subject_id=path[0]["scopeId"]),),
            conversation_scope_partition_keys=(partition,),
        )

    monkeypatch.setattr(conversations, "resolve_conversation_read_visibility", visibility)
    monkeypatch.setattr(usage, "_reporting_entitlement", entitlement)
    app = FastAPI()
    app.include_router(conversations.router, prefix="/api/v1")
    app.include_router(usage.router, prefix="/api/v1")
    app.dependency_overrides[get_current_principal] = lambda: admin
    app.dependency_overrides[usage._resolve_scoped_budget_principal] = lambda: admin
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            listed = await client.get("/api/v1/conversations?scope=tenant")
            assert listed.status_code == 200, listed.text
            row = next(row for row in listed.json()["conversations"] if row["id"] == conversation_id)
            assert row["owner_principal"]["display_name"] == "Customer Name"
            assert row["owner_user_id"] == owner.user_id
            metrics = await client.get("/api/v1/admin/usage/metrics?range=7d")
            assert metrics.status_code == 200, metrics.text
            user = next(row for row in metrics.json()["by_user"] if row["user_id"] == owner.user_id)
            assert user["principal"] == row["owner_principal"]
            assert user["conversations"] == 1
            assert "Private Sibling Name" not in listed.text + metrics.text
    finally:
        set_auth_principal(None)
