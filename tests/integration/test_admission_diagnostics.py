"""C5: explain real admission, never add reporting/outbox money to retained holds."""

from dataclasses import replace
from decimal import Decimal
import importlib
import uuid

from alembic.migration import MigrationContext
from alembic.operations import Operations
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
import pytest
import sqlalchemy as sa

from agentflow_core.app.endpoints import budget, usage
from agentflow_core.budget import funder_runtime
from agentflow_core.budget.active_policy import get_active_budget_policy_in_session
from agentflow_core.budget.funder_admission import admit_prepared_attempt
from agentflow_core.budget.funder_delivery import deliver_funder_events
from agentflow_core.budget.funder_enrollment import enroll_funder
from agentflow_core.budget.identity import canonical_budget_subject_key
from agentflow_core.budget.policy_store import append_budget_policy_version_in_session
from agentflow_core.budget.user_reconciliation import reconcile_users
from agentflow_core.budget.user_redis import UserCounter, UserRedisCounter
from agentflow_core.config import settings as config
from agentflow_core.utils.principal_ref import canonical_principal_id
from tests.fixtures.funder_redis_scripts import around_redis_scripts
from tests.fixtures.principals import authenticated_principal_fixture
from tests.integration.test_durable_attempt_evidence import record, scope
from tests.integration.test_funder_admission import prepared
from tests.integration.test_funder_recovery import recovery_stack

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


def api(monkeypatch, context, authority, *, admin=True):
    monkeypatch.setattr(config.settings, "ENVIRONMENT", "test")
    monkeypatch.setattr(funder_runtime.funder_runtime, "authority", authority)
    principal = authenticated_principal_fixture(
        user_id="qa-admin",
        tenant_name="budget-disposable",
        token_scopes=["agentflow:admin"] if admin else [],
        runtime_budget_context=context,
    )
    app = FastAPI()
    app.include_router(usage.router)
    app.include_router(budget.router)
    app.dependency_overrides[budget.resolve_scoped_budget_principal] = lambda: principal
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://qa")


async def test_diagnostics_equal_admission_across_funders_legacy_users_and_live_pages(monkeypatch):
    """A selected funder is not the sum of tenant-wide user counters; pages survive ordinary reservations."""
    async with recovery_stack(monkeypatch, user_cap=Decimal("7"), opening_amounts=(("0.4", "legacy-only"),)) as (
        sessions,
        database,
        context,
        fence,
        authority,
    ):
        async with database.begin() as conn:
            migration = importlib.import_module("agentflow_core.migrations.versions.0214_budget_change_audit")

            def upgrade(sync):
                with Operations.context(MigrationContext.configure(sync)):
                    migration.upgrade()

            await conn.run_sync(upgrade)
        settled, held = await prepared(context), await prepared(context)
        for attempt in (settled, held):
            await admit_prepared_attempt(sessions, authority, attempt, fence)
        await record(settled)
        assert await deliver_funder_events(sessions, authority, tenant_id=settled.tenant_id) == 1
        other = scope(uuid.uuid4().hex, independent=True)
        other_fence = replace(fence, subject_key=canonical_budget_subject_key(other), generation=uuid.uuid4())
        try:
            other_fence = await enroll_funder(
                sessions, authority, other_fence, context=other, actor="qa", reason="second independent pool"
            )
            await admit_prepared_attempt(sessions, authority, await prepared(other), other_fence)
            # Historical overrides for nonhuman canonical identities must not become human roster rows.
            async with sessions() as session:
                await session.execute(
                    sa.text("INSERT INTO user_budget_config (user_id,monthly_budget_usd) VALUES (:id,1)"),
                    [
                        {"id": canonical_principal_id(provider="qa", issuer="qa://test", subject="worker", kind=kind)}
                        for kind in ("service", "system")
                    ],
                )
                await session.commit()
            assert await reconcile_users(
                sessions, authority, tenant_id="budget-disposable", shard=fence.shard, period_start=fence.period_start
            )
            async with api(monkeypatch, context, authority) as client:
                response = await client.get("/admin/usage/enforcement-reconciliation", params={"limit": 1})
                assert response.status_code == 200, response.text
                first = response.json()
                for _ in range(2):
                    assert first["principals"] == [] and first["next_cursor"] is not None
                    response = await client.get(
                        "/admin/usage/enforcement-reconciliation", params={"limit": 1, "cursor": first["next_cursor"]}
                    )
                    assert response.status_code == 200, response.text
                    first = response.json()
                assert first["primary_budget"]["settled_usd_exact"] == "0.65"
                assert first["primary_budget"]["reserved_usd_exact"] == "1"
                assert first["primary_budget"]["authorized_usd_exact"] == "1.65"
                assert first["primary_budget"]["cap_usd_exact"] == "1000"
                assert first["principals"][0]["principal_id"] == "legacy-only"
                assert first["principals"][0]["settled_usd_exact"] == "0.4"
                assert first["next_cursor"] is not None
                # A normal mutation changes revision; it does not invalidate the stable roster cursor.
                await admit_prepared_attempt(sessions, authority, await prepared(context), fence)
                second = await client.get(
                    "/admin/usage/enforcement-reconciliation", params={"cursor": first["next_cursor"]}
                )
                assert second.status_code == 200, second.text
                page = second.json()
                assert page["next_cursor"] is None and page["projection_revision"] != first["projection_revision"]
                assert [p["principal_id"] for p in page["principals"]] == ["qa"]
                row = page["principals"][0]
                _, user_settled, user_reserved = await UserRedisCounter(authority.redis).read(
                    UserCounter(fence.shard, fence.period_start, "qa")
                )
                assert (user_settled, user_reserved) == (Decimal("0.25"), Decimal("3"))
                assert [
                    row[key]
                    for key in ("settled_usd_exact", "reserved_usd_exact", "authorized_usd_exact", "cap_usd_exact")
                ] == ["0.25", "3", "3.25", "7"]
                assert "pending_spend_usd" not in str(page)
                queried = await client.post(
                    "/admin/usage/enforcement-reconciliation/query", json={"user_ids": ["new-user", "qa", "qa"]}
                )
                assert queried.status_code == 200, queried.text
                rows = queried.json()["principals"]
                assert [r["principal_id"] for r in rows] == ["new-user", "qa"]
                assert rows[0]["authorized_usd_exact"] == "0" and rows[0]["cap_usd_exact"] == "100"
                edited = await client.put(
                    "/admin/budget", json={"tenant_cap_usd": "9.22222", "reason": "exact admission diagnostics QA"}
                )
                assert edited.status_code == 200, edited.text
                exact_cap = await client.post(
                    "/admin/usage/enforcement-reconciliation/query", json={"user_ids": ["qa"]}
                )
                assert exact_cap.status_code == 200, exact_cap.text
                assert exact_cap.json()["primary_budget"]["cap_usd_exact"] == "9.22222"
                assert exact_cap.json()["primary_budget"]["reserved_usd_exact"] == "2"
                too_fine = await client.put("/admin/budget/users", json={"user_id": "qa", "user_cap_usd": "8.251"})
                assert too_fine.status_code == 422
                user_edit = await client.put("/admin/budget/users", json={"user_id": "qa", "user_cap_usd": "8.25"})
                assert user_edit.status_code == 200, user_edit.text
                user_cap = await client.post("/admin/usage/enforcement-reconciliation/query", json={"user_ids": ["qa"]})
                assert user_cap.status_code == 200, user_cap.text
                assert user_cap.json()["principals"][0]["cap_usd_exact"] == "8.25"
                async with sessions() as session:
                    active = await get_active_budget_policy_in_session(session, policy_id="default")
                    await append_budget_policy_version_in_session(
                        session,
                        policy_id="default",
                        document=active.document.model_copy(update={"user_budget_enabled": False}),
                        expected_lock_version=active.lock_version,
                        updated_by_user_id="qa-admin",
                        reason="disabled for QA",
                    )
                    await session.commit()
                disabled = await client.post("/admin/usage/enforcement-reconciliation/query", json={"user_ids": ["qa"]})
                assert disabled.status_code == 200, disabled.text
                row = disabled.json()["principals"][0]
                assert row["authorized_usd_exact"] == "3.25"
                assert row["cap_usd"] is None and row["remaining_usd"] is None and row["limit_enabled"] is False
                changed = await client.get(
                    "/admin/usage/enforcement-reconciliation", params={"cursor": first["next_cursor"]}
                )
                assert changed.status_code == 400 and "policy changed" in changed.json()["detail"]
                async with sessions() as session:
                    await session.execute(
                        sa.text(
                            "INSERT INTO user_budget_config (user_id,monthly_budget_usd) "
                            "VALUES ('afp:v1:human:invalid',1)"
                        )
                    )
                    await session.commit()
                malformed = await client.get("/admin/usage/enforcement-reconciliation")
                assert malformed.status_code == 503
                assert malformed.json()["detail"] == (
                    "Enforcement diagnostics are unavailable until the budget authority is ready. Retry shortly."
                )
        finally:
            keys = [key async for key in authority.redis.scan_iter(match=other_fence.prefix + ":*")]
            if keys:
                await authority.redis.delete(*keys)


async def test_bulk_diagnostics_are_bounded_read_only_and_fail_closed(monkeypatch):
    """One or 500 users cost the same I/O; an unhealthy baseline cannot manufacture zero or recovery writes."""
    async with recovery_stack(monkeypatch, user_cap=Decimal("7")) as (_, database, context, fence, authority):
        sql, redis_calls = [], []
        original_hset = authority.redis.hset

        def observed(_conn, _cursor, statement, *_):
            assert statement.lstrip().upper().startswith("SELECT"), statement
            sql.append(statement)

        async def read_only_script(script, keys, args, run):
            assert database.pool.checkedout() == 0
            redis_calls.append((keys, args))
            return await run()

        async def forbidden_write(*args, **kwargs):
            raise AssertionError("Diagnostic GET requested recovery")

        around_redis_scripts(monkeypatch, authority, read_only_script)
        monkeypatch.setattr(authority.redis, "hset", forbidden_write)
        async with api(monkeypatch, context, authority) as client:
            sa.event.listen(database.sync_engine, "before_cursor_execute", observed)
            try:
                human_id = canonical_principal_id(provider="qa", issuer="qa://test", subject="person", kind="human")
                human = await client.post(
                    "/admin/usage/enforcement-reconciliation/query", json={"user_ids": [human_id]}
                )
                assert human.status_code == 200 and human.json()["principals"][0]["principal_id"] == human_id
                for rejected_id in (
                    canonical_principal_id(provider="qa", issuer="qa://test", subject="worker", kind="service"),
                    canonical_principal_id(provider="qa", issuer="qa://test", subject="worker", kind="system"),
                    "afp:v1:human:invalid",
                ):
                    sql.clear()
                    redis_calls.clear()
                    rejected = await client.post(
                        "/admin/usage/enforcement-reconciliation/query", json={"user_ids": [rejected_id]}
                    )
                    assert rejected.status_code == 422, rejected.text
                    assert sql == [] and redis_calls == []
                counts = []
                for size in (1, 500):
                    sql.clear()
                    redis_calls.clear()
                    response = await client.post(
                        "/admin/usage/enforcement-reconciliation/query",
                        json={"user_ids": [f"user-{i}" for i in range(size)]},
                    )
                    assert response.status_code == 200, response.text
                    assert len(response.json()["principals"]) == size
                    assert all(p["authorized_usd_exact"] == "0" for p in response.json()["principals"])
                    counts.append((len(sql), len(redis_calls)))
                assert (
                    counts[0] == counts[1] and counts[0][1] == 1
                )  # one atomic user batch; funder uses its registered script
            finally:
                sa.event.remove(database.sync_engine, "before_cursor_execute", observed)
            counter = UserCounter(fence.shard, fence.period_start, "qa")
            projection = UserRedisCounter(authority.redis)
            for corrupt in ("state", "users", "attempts", "schema", "revision", "balance", "expiring"):
                if corrupt in {"state", "users", "attempts"}:
                    await authority.redis.delete(counter.prefix + ":" + corrupt)
                elif corrupt == "schema":
                    await original_hset(counter.prefix + ":users", "_schema", "2")
                elif corrupt == "revision":
                    await original_hset(counter.prefix + ":state", "revision", "")
                elif corrupt == "balance":
                    await original_hset(counter.prefix + ":users", counter.member_key, '["NaN","0"]')
                else:
                    await authority.redis.expire(counter.prefix + ":users", 60)
                unavailable = await client.post(
                    "/admin/usage/enforcement-reconciliation/query", json={"user_ids": ["qa"]}
                )
                assert unavailable.status_code == 503 and unavailable.headers["retry-after"] == "30", (
                    corrupt,
                    unavailable.text,
                )
                assert not await authority.redis.exists(counter.prefix + ":recovery")
                await authority.redis.delete(*(counter.prefix + suffix for suffix in (":state", ":users", ":attempts")))
                assert await projection.publish(counter, expected_revision=None, balances={}, attempts={})
            await original_hset(fence.state_key, "policy", "b" * 64)
            fenced = await client.get("/admin/usage/enforcement-reconciliation")
            assert fenced.status_code == 503 and fenced.headers["retry-after"] == "30"
            await original_hset(fence.state_key, "policy", fence.policy_digest)
            invalid = await client.post("/admin/usage/enforcement-reconciliation/query", json={"user_ids": [" qa "]})
            assert invalid.status_code == 422
        async with api(monkeypatch, context, authority, admin=False) as client:
            denied = await client.get("/admin/usage/enforcement-reconciliation")
            assert denied.status_code == 403
