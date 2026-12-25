"""Integration tests for ``GET /api/v1/admin/usage/metrics``.

Requires a real disposable tenant Postgres, mirroring the usage summary
integration tests. The endpoint reads broad tenant-local operational tables
(``conversations`` and ``conversation_parts``), so these tests clear those
source rows around each case.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
import os
from types import SimpleNamespace
import uuid

import pytest
import sqlalchemy as sa

from agentflow_core.app.endpoints import usage_metric_queries
import agentflow_core.app.endpoints.usage as usage_endpoints
from agentflow_core.billing.usage_summary import refresh_usage_summary_day
from agentflow_core.budget.contributions import (
    BudgetReportingEntitlement,
    register_budget_reporting_entitlement_provider,
)
from agentflow_core.budget.identity import canonical_budget_subject_key_for
from agentflow_core.catalog.agent_definition_store import AgentDefinitionStore
from agentflow_core.database.base import DatabaseConfig
from agentflow_core.database.connection import get_database
from agentflow_core.database.postgresql import PostgreSQLSessionPool
from agentflow_core.database.tenant_registry import (
    TenantDatabaseRegistry,
    TenantDatabaseRegistrySettings,
    sessions_are_admission_leases,
)
from agentflow_core.identity.scope_partition import canonical_scope_partition
from agentflow_core.plugins.budget_context import BudgetContext, BudgetLineageRef, BudgetSubject
from tests.fixtures.budget_contributions import restored_budget_contributions  # noqa: F401 - pytest fixture
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id
from tests.integration.api.canonical_usage_columns import (
    CANONICAL_USAGE_COLUMNS_SQL,
    CANONICAL_USAGE_VALUES_SQL,
    canonical_usage_params,
    seed_settled_reporting_attempt,
    truncate_exact_usage_events,
)

pytestmark = [
    pytest.mark.integration,
]

TENANT = os.getenv("TENANT", "")


@pytest.fixture(autouse=True)
async def _cleanup_usage_metric_sources(requires_database):
    db = await get_database()
    async with db.async_session_factory() as session:
        await session.execute(sa.text("DELETE FROM conversation_parts"))
        await session.execute(sa.text("DELETE FROM execution_metrics"))
        await session.execute(sa.text("DELETE FROM conversations"))
        await truncate_exact_usage_events(session)
        await session.execute(sa.text("DELETE FROM agents WHERE id LIKE 'usage_metrics_agent_%'"))
        await session.commit()
    yield
    async with db.async_session_factory() as session:
        await session.execute(sa.text("DELETE FROM conversation_parts"))
        await session.execute(sa.text("DELETE FROM execution_metrics"))
        await session.execute(sa.text("DELETE FROM conversations"))
        await truncate_exact_usage_events(session)
        await session.execute(sa.text("DELETE FROM agents WHERE id LIKE 'usage_metrics_agent_%'"))
        await session.commit()


def _naive_utc(value: datetime) -> datetime:
    return value.astimezone(timezone.utc).replace(tzinfo=None)


async def _insert_agent(*, agent_id: str, agent_name: str) -> None:
    db = await get_database()
    sql = sa.text(
        """
        INSERT INTO agents (id, name, is_system_agent, archived_at)
        VALUES (:agent_id, :agent_name, false, NULL)
        ON CONFLICT (id) DO UPDATE SET name = EXCLUDED.name
        """
    )
    async with db.async_session_factory() as session:
        await session.execute(sql, {"agent_id": agent_id, "agent_name": agent_name})
        await session.commit()


async def _insert_conversation(
    *,
    conversation_id: str,
    user_id: str,
    agent_id: str,
    created_at: datetime,
    partition: str | None = None,
) -> None:
    db = await get_database()
    sql = sa.text(
        """
        INSERT INTO conversations (
            id, owner_user_id, title, agent_id, archived_at, created_at, updated_at, scope_partition_key, origin_type
        )
        VALUES (:conversation_id, :user_id, 'Usage metrics test', :agent_id, NULL, :created_at, :created_at, :partition,
        'user_chat')
        """
    )
    async with db.async_session_factory() as session:
        await session.execute(
            sql,
            {
                "conversation_id": conversation_id,
                "user_id": user_id,
                "agent_id": agent_id,
                "created_at": _naive_utc(created_at),
                "partition": partition,
            },
        )
        await session.commit()


async def _insert_conversation_run(
    *,
    conversation_id: str,
    root_call_id: str,
    user_id: str,
    started_at: datetime,
    duration_ms: int,
    status: str = "completed",
) -> None:
    db = await get_database()
    completed_at = started_at + timedelta(milliseconds=duration_ms)
    sql = sa.text(
        """
        INSERT INTO conversation_runs (
            id, conversation_id, root_call_id, user_id, status, started_at, updated_at, completed_at
        ) VALUES (
            :id, :conversation_id, :root_call_id, :user_id, :status, :started_at, :completed_at, :completed_at
        )
        """
    )
    async with db.async_session_factory() as session:
        await session.execute(
            sql,
            {
                "id": f"usage_metrics_run_{uuid.uuid4().hex}",
                "conversation_id": conversation_id,
                "root_call_id": root_call_id,
                "user_id": user_id,
                "status": status,
                "started_at": _naive_utc(started_at),
                "completed_at": _naive_utc(completed_at),
            },
        )
        await session.commit()


async def _insert_event(
    *,
    user_id: str = canonical_test_user_id("auth0|alice"),
    principal_type: str = "human",
    agent_id: str | None = "usage_metrics_agent_main",
    agent_name: str | None = "Usage Metrics MainAgent",
    provider: str = "anthropic",
    model_name: str = "claude-opus-4-7",
    input_tokens: int = 100,
    output_tokens: int = 200,
    cached_tokens: int = 0,
    cache_write_tokens: int = 0,
    total_cost_usd: float = 0.0,
    duration_ms: int | None = 1000,
    success: bool = True,
    created_at: datetime | None = None,
    conversation_id: str | None = None,
    metadata: dict[str, object] | None = None,
    scope_context: BudgetContext | None = None,
) -> None:
    db = await get_database()
    sql = sa.text(
        """
        INSERT INTO llm_usage_events (
            created_at, tenant_name, usage_event_key, user_id, principal_type,
            agent_id, agent_name, conversation_id, provider, model_name,
            input_tokens, output_tokens, cached_tokens, cache_write_tokens,
            input_cost_usd, output_cost_usd, total_cost_usd,
            pricing_version, duration_ms, success, metadata,
            budget_reporting_lineage,
            """
        + CANONICAL_USAGE_COLUMNS_SQL
        + """
        ) VALUES (
            COALESCE(:created_at, NOW()), :tenant_name, :event_key, :user_id, :principal_type,
            :agent_id, :agent_name, :conversation_id, :provider, :model_name,
            :input_tokens, :output_tokens, :cached_tokens, :cache_write_tokens,
            0, 0, :total_cost_usd,
            '2026-04-23', :duration_ms, :success, CAST(:metadata AS JSONB),
            CAST(:budget_reporting_lineage AS JSONB),
            """
        + CANONICAL_USAGE_VALUES_SQL
        + """
        )
        """
    )
    async with db.async_session_factory() as session:
        event_key = f"usage-metrics-{uuid.uuid4().hex}"
        total = Decimal(str(total_cost_usd))
        charge = canonical_usage_params(
            tenant_name=TENANT, created_at=created_at, total_cost_usd=total, charge_source="provider_receipt"
        )
        if total:
            await seed_settled_reporting_attempt(
                session,
                key=event_key,
                digest=charge["usage_event_digest"],
                tenant=TENANT,
                subject=charge["budget_subject_key"],
                period=charge["budget_period_start"],
                provider=provider,
                model=model_name,
                total=total,
            )
        await session.execute(
            sql,
            {
                "created_at": created_at,
                "tenant_name": TENANT,
                "user_id": user_id,
                "principal_type": principal_type,
                "agent_id": agent_id,
                "agent_name": agent_name,
                "conversation_id": conversation_id,
                "provider": provider,
                "model_name": model_name,
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
                "cached_tokens": cached_tokens,
                "cache_write_tokens": cache_write_tokens,
                "total_cost_usd": total_cost_usd,
                "duration_ms": duration_ms,
                "success": success,
                "metadata": json.dumps(metadata or {}),
                **charge,
                "event_key": event_key,
                "budget_reporting_lineage": json.dumps(
                    [ref.model_dump(by_alias=True) for ref in scope_context.reporting_lineage] if scope_context else []
                ),
                **(
                    {
                        "attribution_provider": scope_context.attribution_subject.provider,
                        "attribution_subject_type": scope_context.attribution_subject.subject_type,
                        "attribution_subject_id": scope_context.attribution_subject.subject_id,
                        "attribution_subject_key": canonical_budget_subject_key_for(
                            scope_context.attribution_subject, context_provider=scope_context.provider
                        ),
                    }
                    if scope_context and scope_context.attribution_subject
                    else {}
                ),
            },
        )
        await session.commit()


async def _insert_part(
    *,
    conversation_id: str,
    part_type: str,
    seq: int,
    started_at: datetime,
    content: str = "",
    call_id: str | None = None,
    parent_call_id: str | None = None,
    root_call_id: str | None = None,
    tool_name: str | None = None,
    status: str | None = "completed",
    duration_ms: int | None = None,
    feedback: str | None = None,
    feedback_updated_at: datetime | None = None,
    error_info: dict[str, object] | None = None,
) -> None:
    db = await get_database()
    completed_at = _naive_utc(started_at + timedelta(milliseconds=duration_ms or 0)) if duration_ms else None
    resolved_call_id = call_id or f"usage_metrics_call_{uuid.uuid4().hex}"
    resolved_root_call_id = root_call_id or f"usage_metrics_root_{uuid.uuid4().hex}"
    sql = sa.text(
        """
        INSERT INTO conversation_parts (
            id, conversation_id, part_type, seq, content, call_id, parent_call_id, root_call_id,
            tool_name, status, started_at, completed_at, duration_ms, feedback,
            feedback_updated_at, error_info
        ) VALUES (
            :id, :conversation_id, :part_type, :seq, :content, :call_id, :parent_call_id, :root_call_id,
            :tool_name, :status, :started_at, :completed_at, :duration_ms, :feedback,
            :feedback_updated_at, :error_info
        )
        """
    ).bindparams(sa.bindparam("error_info", type_=sa.JSON(none_as_null=True)))
    async with db.async_session_factory() as session:
        await session.execute(
            sql,
            {
                "id": f"usage_metrics_part_{uuid.uuid4().hex}",
                "conversation_id": conversation_id,
                "part_type": part_type,
                "seq": seq,
                "content": content,
                "call_id": resolved_call_id,
                "parent_call_id": parent_call_id,
                "root_call_id": resolved_root_call_id,
                "tool_name": tool_name,
                "status": status,
                "started_at": _naive_utc(started_at),
                "completed_at": completed_at,
                "duration_ms": duration_ms,
                "feedback": feedback,
                "feedback_updated_at": _naive_utc(feedback_updated_at) if feedback_updated_at else None,
                "error_info": error_info,
            },
        )
        await session.commit()


@pytest.mark.usefixtures("restored_budget_contributions")
@pytest.mark.asyncio
async def test_usage_metrics_isolates_hqs_accounts_and_empty_chats(
    app_dependency_overrides, authed_client, monkeypatch
):
    agent = "usage_metrics_agent_scope"
    await _insert_agent(agent_id=agent, agent_name="Scoped metrics")
    now = datetime.now(timezone.utc) - timedelta(days=1)
    subjects = {
        account: BudgetSubject(provider="fabrikam", subjectType="account", subjectId=account)
        for account in ("account-a1", "account-a2", "account-b1")
    }
    hqs = {
        name: BudgetSubject(provider="fabrikam", subjectType="hq", subjectId=name)
        for name in ("hq-a", "hq-b", "hq-empty")
    }

    def partition(hq, account):
        return canonical_scope_partition(
            TENANT,
            [
                {"provider": "fabrikam", "scopeType": kind, "scopeId": value}
                for kind, value in (("product", "product-1"), ("hq", hq), ("account", account))
            ],
        )

    contexts = {}
    for account, hq, requests in (("account-a1", "hq-a", 2), ("account-a2", "hq-a", 1), ("account-b1", "hq-b", 3)):
        context = BudgetContext(
            provider="fabrikam",
            funderSubject=subjects[account],
            attributionSubject=subjects[account],
            reportingLineage=(BudgetLineageRef(provider="fabrikam", subjectType="hq", subjectId=hq),),
        )
        contexts[account] = context
        user = canonical_test_user_id(account)
        conv = f"usage_metrics_conv_{account}"
        await _insert_conversation(
            conversation_id=conv, user_id=user, agent_id=agent, created_at=now, partition=partition(hq, account)
        )
        for _ in range(requests):
            await _insert_event(
                user_id=user,
                agent_id=agent,
                agent_name="Scoped metrics",
                conversation_id=conv,
                created_at=now,
                scope_context=context,
                duration_ms=200,
            )
        previous = now - timedelta(days=8)
        await _insert_conversation(
            conversation_id=f"prior-{conv}",
            user_id=user,
            agent_id=agent,
            created_at=previous,
            partition=partition(hq, account),
        )
        for _ in range({"account-a1": 1, "account-a2": 2, "account-b1": 6}[account]):
            await _insert_event(
                user_id=user,
                agent_id=agent,
                conversation_id=f"prior-{conv}",
                created_at=previous,
                scope_context=context,
                duration_ms=100,
            )
        await _insert_part(
            conversation_id=conv, part_type="tool_request", seq=1, started_at=now, tool_name="scope_tool"
        )
        await _insert_part(
            conversation_id=conv, part_type="sub_agent_request", seq=2, started_at=now, tool_name="ScopeResearch"
        )
        await _insert_conversation_run(
            conversation_id=conv, root_call_id=f"root-{account}", user_id=user, started_at=now, duration_ms=100
        )

    # Exercise cached rows with overlapping model names across reporting scopes.
    # The late events below must invalidate this day and switch back to the ledger.
    db = await get_database()
    for _ in range(10):
        async with db.async_session_factory() as session, session.begin():
            if await refresh_usage_summary_day(session, tenant=TENANT) is None:
                break

    # A chat and tool call with no LLM event still belong to the selected account.
    await _insert_conversation(
        conversation_id="usage_metrics_empty_chat",
        user_id=canonical_test_user_id("account-a1"),
        agent_id=agent,
        created_at=now,
        partition=partition("hq-a", "account-a1"),
    )
    await _insert_part(
        conversation_id="usage_metrics_empty_chat",
        part_type="tool_request",
        seq=1,
        started_at=now,
        tool_name="scope_tool",
    )
    selected = {"value": None}

    async def entitlement(**_request):
        return selected["value"]

    register_budget_reporting_entitlement_provider(entitlement)
    app_dependency_overrides[usage_endpoints.resolve_scoped_budget_principal] = lambda: authenticated_principal_fixture(
        user_id=canonical_test_user_id("auth0|tenant-admin"),
        tenant_name=TENANT,
        token_scopes=["agentflow:admin"],
    ).model_copy(update={"runtime_budget_context": contexts["account-a1"]})
    async with authed_client as client:
        for hq, accounts, expected, request_change, chat_change in (
            ("hq-a", ("account-a1", "account-a2"), (3, 2, 3, 3), 0, 50),
            ("hq-b", ("account-b1",), (3, 1, 1, 1), -50, 0),
            ("hq-empty", (), (0, 0, 0, 0), 0, 0),
            ("hq-a", ("account-a1",), (2, 1, 2, 2), 100, 100),
            ("hq-a", ("account-a2",), (1, 1, 1, 1), -50, 0),
        ):
            selected["value"] = BudgetReportingEntitlement.for_attribution_subjects(
                tuple(subjects[a] for a in accounts) or (hqs[hq],),
                required_lineage_subject=hqs[hq],
                conversation_scope_partition_keys=tuple(partition(hq, a) for a in accounts),
            )
            response = await client.get("/api/v1/admin/usage/metrics?range=7d")
            assert response.status_code == 200, response.text
            payload = response.json()
            totals = payload["totals"]
            assert tuple(totals[key] for key in ("requests", "active_users", "conversations", "tool_calls")) == expected
            assert sum(row["requests"] for row in payload["by_day"]) == expected[0]
            assert sum(row["requests"] for row in payload["by_model"]) == expected[0]
            assert sum(row["requests"] for row in payload["by_user"]) == expected[0]
            assert sum(row["requests"] for row in payload["by_agent"]) == expected[0]
            assert sum(row["tool_calls"] for row in payload["heatmap"]) == expected[3]
            day = now.date().isoformat()
            assert [row["daily_counts"] for row in payload["by_model"]] == ([{day: expected[0]}] if accounts else [])
            assert [row["daily_counts"] for row in payload["by_tool"]] == ([{day: expected[3]}] if accounts else [])
            assert [row["daily_counts"] for row in payload["by_sub_agent"]] == (
                [{day: len(accounts)}] if accounts else []
            )
            comparison = payload["comparison"]
            assert comparison["requests_percent_change"] == request_change
            assert comparison["active_users_percent_change"] == 0
            assert comparison["conversations_percent_change"] == chat_change
            assert comparison["p95_request_duration_ms_percent_change"] == (100 if accounts else None)
            deferred = await client.get(
                "/api/v1/admin/usage/metrics/comparison", params={"range": "7d", "since": payload["since"]}
            )
            assert deferred.status_code == 200, deferred.text
            assert {key: deferred.json()["comparison"][key] for key in comparison} == comparison

        # Legacy chats have no partition. Mixed-scope events cannot establish
        # ownership of their operational parts, so only the ledger is counted.
        legacy = "usage_metrics_legacy_mixed"
        await _insert_conversation(
            conversation_id=legacy, user_id=canonical_test_user_id("account-a2"), agent_id=agent, created_at=now
        )
        for account in ("account-a2", "account-b1"):
            await _insert_event(
                user_id=canonical_test_user_id(account),
                agent_id=agent,
                agent_name="Scoped metrics",
                conversation_id=legacy,
                created_at=now,
                scope_context=contexts[account],
            )
        await _insert_part(
            conversation_id=legacy, part_type="tool_request", seq=1, started_at=now, tool_name="scope_tool"
        )
        response = await client.get("/api/v1/admin/usage/metrics?range=7d")
        assert response.status_code == 200, response.text
        totals = response.json()["totals"]
        assert (totals["requests"], totals["conversations"], totals["tool_calls"]) == (2, 1, 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/metrics", "/metrics/skills"])
async def test_usage_metrics_rejects_incomplete_selection_instead_of_returning_tenant_totals(authed_client, path):
    async with authed_client as client:
        response = await client.get(f"/api/v1/admin/usage{path}", headers={"x-agentflow-scope-type": "hq"})
    assert response.status_code == 403
    assert response.json()["code"] == "scope_headers_incomplete"
    assert response.json()["detail"] == "Budget scope headers must identify one complete selected scope."


@pytest.mark.asyncio
async def test_usage_metrics_rejects_non_admin_users(non_admin_client):
    async with non_admin_client as client:
        resp = await client.get("/api/v1/admin/usage/metrics")
        assert resp.status_code == 403, resp.text
        comparison = await client.get(
            "/api/v1/admin/usage/metrics/comparison",
            params={
                "range": "7d",
                "since": usage_endpoints._resolve_since("7d", datetime.now(timezone.utc)).isoformat(),
            },
        )
        assert comparison.status_code == 403, comparison.text
        skills = await client.get("/api/v1/admin/usage/metrics/skills")
        assert skills.status_code == 403, skills.text


@pytest.mark.asyncio
async def test_usage_metrics_reports_complete_unless_a_deadline_is_configured(authed_client, monkeypatch):
    # Any configured deadline expires at once, so every report is "too slow"
    # for it. Without one (the default) overlapping reports complete.
    def expiring_timeout(seconds: float | None) -> asyncio.Timeout:
        return asyncio.timeout(None if seconds is None else 0)

    monkeypatch.setattr(usage_endpoints, "asyncio", SimpleNamespace(**(vars(asyncio) | {"timeout": expiring_timeout})))
    url = "/api/v1/admin/usage/metrics?range=7d"
    async with authed_client as client:
        overlapping = await asyncio.wait_for(asyncio.gather(*(client.get(url) for _ in range(6))), timeout=60)
        assert [resp.status_code for resp in overlapping] == [200] * 6, overlapping[0].text
        assert len({json.dumps(resp.json()["totals"], sort_keys=True) for resp in overlapping}) == 1

        monkeypatch.setattr(usage_endpoints, "USAGE_METRICS_DEADLINE_SECONDS", 15)
        timed_out = await client.get(url)
        assert timed_out.status_code == 504
        assert timed_out.json()["code"] == "usage_timeout"
        assert timed_out.json()["detail"] == "Usage reporting is taking too long. Please retry."
        assert timed_out.headers["Retry-After"] == "30"

        monkeypatch.setattr(usage_endpoints, "USAGE_METRICS_DEADLINE_SECONDS", None)
        assert (await client.get(url)).status_code == 200


@pytest.mark.asyncio
async def test_usage_metrics_overlapping_reports_use_one_query_per_admission_lease(authed_client, monkeypatch):
    # Managed registry with its documented defaults: 12 leases per tenant and
    # a 1 s admission wait. Five reports share one gate of four leases, so no
    # report waits on bounded admission behind another report's queries.
    # Count queries on every checkout directly: two queries per lease must
    # fail this contract regardless of connection startup or runner speed.
    # Artificial pg_sleep pacing would also charge cold connection setup
    # against the admission budget and make the result timing-dependent.
    monkeypatch.setenv("DB_POOL_SIZE", "5")
    monkeypatch.setenv("DB_MAX_OVERFLOW", "10")
    tenant_db = await get_database()
    registry = TenantDatabaseRegistry(
        create_database=lambda _tenant: PostgreSQLSessionPool(
            DatabaseConfig(
                database_type="postgresql",
                connection_string=tenant_db.engine.url.render_as_string(hide_password=False),
                pool_size=5,
                max_overflow=10,
            )
        ),
        max_instances=1,
        settings=TenantDatabaseRegistrySettings(
            enabled=True, tenant_admission_limit=12, process_admission_limit=50, admission_timeout_seconds=1.0
        ),
    )
    db = await registry.get_or_create(TENANT)
    checkouts: list[int] = []
    leases = {"held": 0, "peak": 0}

    def checkout(_conn, record, _proxy):
        record.info["usage_test_lease"] = len(checkouts)
        checkouts.append(0)
        leases["held"] += 1
        leases["peak"] = max(leases["peak"], leases["held"])

    def checkin(_conn, _record):
        leases["held"] -= 1

    def record_statement(conn, _cursor, _statement, _parameters, _context, _many):
        checkouts[conn.info["usage_test_lease"]] += 1

    async def managed_database():
        return db

    sa.event.listen(db.engine.sync_engine, "checkout", checkout)
    sa.event.listen(db.engine.sync_engine, "checkin", checkin)
    sa.event.listen(db.engine.sync_engine, "before_cursor_execute", record_statement)
    monkeypatch.setattr(usage_endpoints, "get_database", managed_database)
    try:
        async with authed_client as client:
            url = "/api/v1/admin/usage/metrics?range=7d"
            responses = await asyncio.wait_for(asyncio.gather(*(client.get(url) for _ in range(5))), timeout=120)
    finally:
        await registry.shutdown()

    assert [resp.status_code for resp in responses] == [200] * 5, [resp.text[:200] for resp in responses]
    # One query per lease. Empty reports skip profile enrichment; active-user
    # and conversation counts share one statement.
    assert checkouts and all(count == 1 for count in checkouts)
    assert len(checkouts) <= 17 * 5
    # Overlapping reports share one gate: usage never holds more than four of
    # the tenant's twelve leases, whatever the runner speed.
    assert leases["peak"] <= usage_endpoints._USAGE_METRICS_QUERY_CONCURRENCY


@pytest.mark.asyncio
async def test_usage_metrics_empty_state_returns_seeded_ranges(authed_client):
    db = await get_database()
    statements: list[str] = []
    checkouts: list[int] = []

    def capture(_conn, _cursor, statement, _parameters, _context, _many):
        statements.append(statement)
        checkouts[_conn.info["usage_test_lease"]] += 1

    def checkout(_conn, record, _proxy):
        record.info["usage_test_lease"] = len(checkouts)
        checkouts.append(0)

    sa.event.listen(db.engine.sync_engine, "before_cursor_execute", capture)
    sa.event.listen(db.engine.sync_engine, "checkout", checkout)
    try:
        async with authed_client as client:
            resp = await client.get("/api/v1/admin/usage/metrics?range=7d")
    finally:
        sa.event.remove(db.engine.sync_engine, "before_cursor_execute", capture)
        sa.event.remove(db.engine.sync_engine, "checkout", checkout)

    # Reporting retains its aggregates while bounding each lease: two queries
    # on a plain pool session, one on a managed-registry lease (which other
    # sessions can only wait for until the admission timeout).
    assert 0 < len(statements) <= 17
    if sessions_are_admission_leases(db):
        assert checkouts == [1] * len(statements)
    else:
        assert sorted(checkouts) == [1] * (len(statements) % 2) + [2] * (len(statements) // 2)

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["range"] == "7d"
    assert body["totals"]["requests"] == 0
    assert body["totals"]["success_rate"] is None
    assert body["totals"]["active_users"] == 0
    assert body["totals"]["conversations"] == 0
    assert body["totals"]["tool_calls"] == 0
    assert body["totals"]["feedback_total"] == 0
    assert body["totals"]["feedback_coverage"] is None
    assert len(body["by_day"]) == 7
    assert all(row["requests"] == 0 and row["tool_calls"] == 0 for row in body["by_day"])
    assert body["by_model"] == []
    assert body["by_tool"] == []
    assert body["by_user"] == []
    assert body["by_agent"] == []
    assert len(body["heatmap"]) == 7 * 24
    assert all(bucket["requests"] == 0 and bucket["tool_calls"] == 0 for bucket in body["heatmap"])


@pytest.mark.asyncio
@pytest.mark.parametrize("days", [7, 30, 90])
async def test_usage_headline_comparison_uses_disjoint_calendar_windows(authed_client, days):
    from agentflow_core.app.endpoints.usage import _resolve_since

    now = datetime.now(timezone.utc)
    since = _resolve_since(f"{days}d", now)
    previous_since = since - timedelta(days=days)
    alice = canonical_test_user_id("auth0|alice")
    bob = canonical_test_user_id("auth0|bob")
    await _insert_agent(agent_id="usage_metrics_agent_main", agent_name="Usage Metrics MainAgent")
    for offset in range(2):
        await _insert_conversation(
            conversation_id=f"prior-{uuid.uuid4().hex}",
            user_id=bob,
            agent_id="usage_metrics_agent_main",
            created_at=previous_since + timedelta(hours=offset),
        )
    await _insert_conversation(
        conversation_id=f"current-{uuid.uuid4().hex}",
        user_id=alice,
        agent_id="usage_metrics_agent_main",
        created_at=since,
    )
    await _insert_event(user_id=alice, created_at=previous_since, duration_ms=100)
    await _insert_event(
        user_id=canonical_test_user_id("service|worker"),
        principal_type="service",
        created_at=since - timedelta(microseconds=1),
        duration_ms=100,
    )
    await _insert_event(created_at=previous_since - timedelta(microseconds=1), duration_ms=9999)
    for offset in range(3):
        await _insert_event(user_id=alice, created_at=since + timedelta(seconds=offset), duration_ms=200)
    async with authed_client as client:
        response = await client.get(f"/api/v1/admin/usage/metrics?range={days}d")
        assert response.status_code == 200, response.text
        assert response.json()["comparison"] == {
            "previous_since": previous_since.isoformat(),
            "previous_until": since.isoformat(),
            "requests_percent_change": 50.0,
            "active_users_percent_change": -50.0,
            "conversations_percent_change": -50.0,
            "p95_request_duration_ms_percent_change": 100.0,
        }
        metrics = await client.get(
            "/api/v1/admin/usage/metrics", params={"range": f"{days}d", "include_comparison": False}
        )
        assert metrics.status_code == 200, metrics.text
        assert metrics.json()["comparison"] is None
        assert metrics.json()["totals"] == response.json()["totals"]
        route = "/api/v1/admin/usage/metrics/comparison"
        deferred = await client.get(route, params={"range": f"{days}d", "since": metrics.json()["since"]})
        assert deferred.status_code == 200, deferred.text
        payload = deferred.json()
        assert payload["range"] == f"{days}d"
        comparison = payload["comparison"]
        assert {key: comparison[key] for key in response.json()["comparison"]} == response.json()["comparison"]
        assert comparison["avg_request_duration_ms_percent_change"] == 100.0
        assert comparison["requests_per_active_user_percent_change"] == 200.0
        assert comparison["success_rate_percentage_point_change"] == 0.0
        assert comparison["p95_tool_duration_ms_percent_change"] is None

        for invalid_since in (
            previous_since,
            since - timedelta(days=1),
            since + timedelta(days=1),
            since.replace(tzinfo=None),
        ):
            mismatch = await client.get(route, params={"range": f"{days}d", "since": invalid_since.isoformat()})
            assert mismatch.status_code == 422, mismatch.text
        history = await client.get("/api/v1/admin/usage/metrics?range=all")
        assert history.status_code == 200, history.text
        assert history.json()["comparison"] is None
        all_time = await client.get(route, params={"range": "all", "since": history.json()["since"]})
        assert all_time.status_code == 200, all_time.text
        assert all_time.json()["comparison"] is None


@pytest.mark.asyncio
async def test_usage_deferred_comparison_query_budget_is_independent_of_event_count(authed_client):
    db = await get_database()
    statements = []

    def capture(_conn, _cursor, statement, _parameters, _context, _many):
        statements.append(statement)

    since = usage_endpoints._resolve_since("7d", datetime.now(timezone.utc))
    async with authed_client as client:
        for count in (1, 30):
            for _ in range(count):
                await _insert_event(created_at=since, duration_ms=100)
            sa.event.listen(db.engine.sync_engine, "before_cursor_execute", capture)
            try:
                response = await client.get(
                    "/api/v1/admin/usage/metrics/comparison", params={"range": "7d", "since": since.isoformat()}
                )
            finally:
                sa.event.remove(db.engine.sync_engine, "before_cursor_execute", capture)
            assert response.status_code == 200, response.text
            assert len(statements) == 8
            statements.clear()
        sa.event.listen(db.engine.sync_engine, "before_cursor_execute", capture)
        try:
            response = await client.get(
                "/api/v1/admin/usage/metrics/comparison",
                params={"range": "all", "since": datetime(1970, 1, 1, tzinfo=timezone.utc).isoformat()},
            )
        finally:
            sa.event.remove(db.engine.sync_engine, "before_cursor_execute", capture)
        assert response.status_code == 200, response.text
        assert response.json()["comparison"] is None
        assert statements == []


@pytest.mark.asyncio
async def test_usage_headline_comparison_without_baselines_is_nullable(authed_client):
    await _insert_agent(agent_id="usage_metrics_agent_main", agent_name="Usage Metrics MainAgent")
    await _insert_event(duration_ms=200)
    await _insert_conversation(
        conversation_id=f"current-{uuid.uuid4().hex}",
        user_id=canonical_test_user_id("auth0|alice"),
        agent_id="usage_metrics_agent_main",
        created_at=datetime.now(timezone.utc),
    )
    async with authed_client as client:
        response = await client.get("/api/v1/admin/usage/metrics?range=7d")
    assert response.status_code == 200, response.text
    comparison = response.json()["comparison"]
    assert all(
        comparison[field] is None
        for field in (
            "requests_percent_change",
            "active_users_percent_change",
            "conversations_percent_change",
            "p95_request_duration_ms_percent_change",
        )
    )


@pytest.mark.asyncio
async def test_duration_stats_preserve_weighted_means_across_publication_old_workers_and_repair(authed_client):
    day = datetime.now(timezone.utc) - timedelta(days=1)
    for duration in (100, None, 300):
        await _insert_event(created_at=day, duration_ms=duration)
    await _insert_event(duration_ms=800)
    db = await get_database()

    async def verify(client, *, historical, combined, requests):
        response = await client.get("/api/v1/admin/usage/metrics?range=7d")
        assert response.status_code == 200, response.text
        result = response.json()
        daily = next(row for row in result["by_day"] if row["date"] == day.date().isoformat())
        assert daily["avg_request_duration_ms"] == pytest.approx(historical)
        for dimension in ("by_user", "by_agent"):
            assert len(result[dimension]) == 1
            row = result[dimension][0]
            assert row["requests"] == requests
            assert row["avg_request_duration_ms"] == pytest.approx(combined)

    async with authed_client as client:
        async with db.async_session_factory() as session, session.begin():
            assert await refresh_usage_summary_day(session, tenant=TENANT) == day.date()
        await verify(client, historical=200, combined=400, requests=4)
        async with db.async_session_factory() as session, session.begin():
            # Pre-upgrade rows and rows replaced by an old worker have NULL statistics.
            await session.execute(sa.text("UPDATE usage_summary_daily SET duration_samples=NULL, duration_sum_ms=NULL"))
        await verify(client, historical=200, combined=400, requests=4)
        async with db.async_session_factory() as session, session.begin():
            assert await refresh_usage_summary_day(session, tenant=TENANT, backfill_durations=True) == day.date()
        await _insert_event(created_at=day, duration_ms=0)
        await verify(client, historical=400 / 3, combined=300, requests=5)


@pytest.mark.asyncio
async def test_usage_metrics_by_day_active_users_unions_usage_and_conversations(authed_client):
    now = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    agent_id = "usage_metrics_agent_daily_active_users"

    await _insert_agent(agent_id=agent_id, agent_name="Daily Active Users Agent")
    await _insert_event(
        user_id=canonical_test_user_id("auth0|alice"),
        agent_id=agent_id,
        agent_name="Daily Active Users Agent",
        created_at=now,
    )
    await _insert_conversation(
        conversation_id="usage_metrics_conv_daily_active_bob",
        user_id=canonical_test_user_id("auth0|bob"),
        agent_id=agent_id,
        created_at=now,
    )

    async with authed_client as client:
        resp = await client.get("/api/v1/admin/usage/metrics?range=7d")

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["totals"]["active_users"] == 2
    populated_day = next(row for row in body["by_day"] if row["date"] == now.strftime("%Y-%m-%d"))
    assert populated_day["active_users"] == 2


@pytest.mark.asyncio
async def test_usage_metrics_aggregates_requests_latency_feedback_tools_and_heatmap(authed_client):
    now = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    main_agent_id = "usage_metrics_agent_main"
    sub_agent_id = "usage_metrics_agent_sub"
    alice_conv_id = "usage_metrics_conv_alice"
    bob_conv_id = "usage_metrics_conv_bob"
    main_model_first_input_tokens = 100
    main_model_second_input_tokens = 50
    failed_model_input_tokens = 20
    cached_input_tokens = 25
    cache_write_tokens = 5
    total_input_tokens = main_model_first_input_tokens + main_model_second_input_tokens + failed_model_input_tokens
    main_model_input_tokens = main_model_first_input_tokens + main_model_second_input_tokens

    await _insert_agent(agent_id=main_agent_id, agent_name="Usage Metrics MainAgent")
    await _insert_agent(agent_id=sub_agent_id, agent_name="Usage Metrics SubAgent")
    await _insert_conversation(
        conversation_id=alice_conv_id,
        user_id=canonical_test_user_id("auth0|alice"),
        agent_id=main_agent_id,
        created_at=now,
    )
    await _insert_conversation(
        conversation_id=bob_conv_id,
        user_id=canonical_test_user_id("auth0|bob"),
        agent_id=sub_agent_id,
        created_at=now,
    )

    await _insert_event(
        user_id=canonical_test_user_id("auth0|alice"),
        agent_id=main_agent_id,
        agent_name="Usage Metrics MainAgent",
        model_name="claude-opus-4-7",
        input_tokens=main_model_first_input_tokens,
        output_tokens=40,
        cached_tokens=cached_input_tokens,
        cache_write_tokens=cache_write_tokens,
        duration_ms=1000,
        created_at=now,
    )
    await _insert_event(
        user_id=canonical_test_user_id("auth0|alice"),
        principal_type="service",
        agent_id=main_agent_id,
        agent_name="Legacy MainAgent",
        model_name="claude-opus-4-7",
        input_tokens=main_model_second_input_tokens,
        output_tokens=30,
        duration_ms=3000,
        created_at=now,
    )
    await _insert_event(
        user_id=canonical_test_user_id("auth0|bob"),
        agent_id=sub_agent_id,
        agent_name="Usage Metrics SubAgent",
        model_name="claude-sonnet-4-5",
        input_tokens=failed_model_input_tokens,
        output_tokens=10,
        duration_ms=5000,
        success=False,
        created_at=now,
    )

    main_root_call_id = "usage_metrics_root_main"
    bob_root_call_id = "usage_metrics_root_bob"
    alice_sub_agent_call_id = "usage_metrics_sub_call_alice"
    bob_sub_agent_call_id = "usage_metrics_sub_call_bob"
    await _insert_conversation_run(
        conversation_id=alice_conv_id,
        root_call_id=main_root_call_id,
        user_id=canonical_test_user_id("auth0|alice"),
        duration_ms=6500,
        started_at=now,
    )
    await _insert_part(
        conversation_id=alice_conv_id,
        part_type="agent_reasoning",
        seq=1,
        call_id=main_root_call_id,
        root_call_id=main_root_call_id,
        duration_ms=800,
        started_at=now,
    )
    await _insert_part(
        conversation_id=alice_conv_id,
        part_type="tool_request",
        seq=2,
        call_id="usage_metrics_root_tool_search",
        parent_call_id=main_root_call_id,
        root_call_id=main_root_call_id,
        tool_name="search_web",
        duration_ms=1000,
        started_at=now,
    )
    await _insert_part(
        conversation_id=alice_conv_id,
        part_type="sub_agent_request",
        seq=3,
        call_id=alice_sub_agent_call_id,
        parent_call_id=main_root_call_id,
        root_call_id=main_root_call_id,
        tool_name="ResearchAgent",
        duration_ms=2000,
        started_at=now,
    )
    await _insert_part(
        conversation_id=bob_conv_id,
        part_type="sub_agent_request",
        seq=1,
        call_id=bob_sub_agent_call_id,
        root_call_id=bob_root_call_id,
        tool_name="DataAgent",
        status="failed",
        duration_ms=4000,
        started_at=now,
    )
    await _insert_part(
        conversation_id=alice_conv_id,
        part_type="agent_reasoning",
        seq=4,
        call_id=alice_sub_agent_call_id,
        parent_call_id=alice_sub_agent_call_id,
        root_call_id=main_root_call_id,
        duration_ms=700,
        started_at=now,
    )
    await _insert_part(
        conversation_id=alice_conv_id,
        part_type="agent_text",
        seq=5,
        call_id=alice_sub_agent_call_id,
        parent_call_id=alice_sub_agent_call_id,
        root_call_id=main_root_call_id,
        content="Sub-agent synthesis",
        duration_ms=400,
        started_at=now,
    )
    await _insert_part(
        conversation_id=bob_conv_id,
        part_type="agent_reasoning",
        seq=2,
        call_id=bob_sub_agent_call_id,
        parent_call_id=bob_sub_agent_call_id,
        root_call_id=bob_root_call_id,
        duration_ms=900,
        started_at=now,
    )
    await _insert_part(
        conversation_id=bob_conv_id,
        part_type="agent_text",
        seq=3,
        call_id=bob_sub_agent_call_id,
        parent_call_id=bob_sub_agent_call_id,
        root_call_id=bob_root_call_id,
        content="Sub-agent failed synthesis",
        duration_ms=600,
        started_at=now,
    )
    await _insert_part(
        conversation_id=alice_conv_id,
        part_type="tool_request",
        seq=6,
        parent_call_id=alice_sub_agent_call_id,
        root_call_id=main_root_call_id,
        tool_name="search_web",
        duration_ms=600,
        started_at=now,
    )
    await _insert_part(
        conversation_id=alice_conv_id,
        part_type="tool_request",
        seq=7,
        parent_call_id=alice_sub_agent_call_id,
        root_call_id=main_root_call_id,
        tool_name="search_web",
        duration_ms=1200,
        started_at=now,
    )
    await _insert_part(
        conversation_id=bob_conv_id,
        part_type="tool_request",
        seq=4,
        parent_call_id=bob_sub_agent_call_id,
        root_call_id=bob_root_call_id,
        tool_name="resolve_users",
        status="failed",
        duration_ms=2400,
        started_at=now,
    )
    await _insert_part(
        conversation_id=alice_conv_id,
        part_type="agent_text",
        seq=8,
        call_id=main_root_call_id,
        root_call_id=main_root_call_id,
        content="Helpful answer",
        duration_ms=500,
        feedback="thumbs_up",
        feedback_updated_at=now,
        started_at=now,
    )
    await _insert_part(
        conversation_id=bob_conv_id,
        part_type="agent_text",
        seq=5,
        content="Less helpful answer",
        feedback="thumbs_down",
        feedback_updated_at=now,
        started_at=now,
    )
    await _insert_part(
        conversation_id=bob_conv_id,
        part_type="agent_text",
        seq=6,
        content="Unrated answer",
        started_at=now,
    )

    async with authed_client as client:
        resp = await client.get("/api/v1/admin/usage/metrics?range=7d")

    assert resp.status_code == 200, resp.text
    body = resp.json()
    totals = body["totals"]
    assert totals["requests"] == 3
    assert totals["failed_requests"] == 1
    assert totals["success_rate"] == pytest.approx(66.666666)
    assert totals["input_tokens"] == total_input_tokens
    assert totals["output_tokens"] == 80
    assert totals["cached_tokens"] == cached_input_tokens
    assert totals["cache_write_tokens"] == cache_write_tokens
    assert totals["uncached_input_tokens"] == total_input_tokens - cached_input_tokens - cache_write_tokens
    assert totals["cache_hit_rate"] == pytest.approx(cached_input_tokens / total_input_tokens)
    assert totals["total_tokens"] == 250
    assert totals["active_users"] == 2
    assert totals["conversations"] == 2
    assert totals["tool_calls"] == 4
    assert totals["failed_tool_calls"] == 1
    assert totals["tool_success_rate"] == pytest.approx(75.0)
    assert totals["sub_agent_calls"] == 2
    assert totals["failed_sub_agent_calls"] == 1
    assert totals["sub_agent_success_rate"] == pytest.approx(50.0)
    assert totals["feedback_total"] == 2
    assert totals["feedback_thumbs_up"] == 1
    assert totals["feedback_thumbs_down"] == 1
    assert totals["feedback_positive_rate"] == pytest.approx(50.0)
    assert totals["feedback_coverage"] == pytest.approx(66.666666)
    assert totals["assistant_messages"] == 3
    assert totals["avg_request_duration_ms"] == pytest.approx(3000.0)
    assert totals["p50_request_duration_ms"] == pytest.approx(3000.0)
    assert totals["p95_request_duration_ms"] == pytest.approx(4800.0)
    assert totals["avg_tool_duration_ms"] == pytest.approx(1300.0)
    assert totals["avg_main_agent_run_duration_ms"] == pytest.approx(6500.0)
    assert totals["p95_main_agent_run_duration_ms"] == pytest.approx(6500.0)
    assert totals["avg_main_agent_reasoning_duration_ms"] == pytest.approx(800.0)
    assert totals["p95_main_agent_reasoning_duration_ms"] == pytest.approx(800.0)
    assert totals["avg_main_agent_response_duration_ms"] == pytest.approx(500.0)
    assert totals["p95_main_agent_response_duration_ms"] == pytest.approx(500.0)
    assert totals["avg_main_agent_direct_tool_duration_ms"] == pytest.approx(1000.0)
    assert totals["p95_main_agent_direct_tool_duration_ms"] == pytest.approx(1000.0)
    assert totals["avg_main_agent_sub_agent_duration_ms"] == pytest.approx(3000.0)
    assert totals["p95_main_agent_sub_agent_duration_ms"] == pytest.approx(3900.0)
    assert totals["avg_sub_agent_duration_ms"] == pytest.approx(3000.0)
    assert totals["p50_sub_agent_duration_ms"] == pytest.approx(3000.0)
    assert totals["p95_sub_agent_duration_ms"] == pytest.approx(3900.0)
    assert totals["avg_sub_agent_reasoning_duration_ms"] == pytest.approx(800.0)
    assert totals["p95_sub_agent_reasoning_duration_ms"] == pytest.approx(890.0)
    assert totals["avg_sub_agent_response_duration_ms"] == pytest.approx(500.0)
    assert totals["p95_sub_agent_response_duration_ms"] == pytest.approx(590.0)
    assert totals["avg_sub_agent_nested_tool_duration_ms"] == pytest.approx(2100.0)
    assert totals["p95_sub_agent_nested_tool_duration_ms"] == pytest.approx(2370.0)
    assert totals["avg_tool_calls_per_sub_agent_call"] == pytest.approx(1.5)
    assert totals["avg_tokens_per_request"] == pytest.approx(250 / 3)
    assert totals["requests_per_active_user"] == pytest.approx(1.5)

    by_model = {row["model"]: row for row in body["by_model"]}
    assert by_model["claude-opus-4-7"]["requests"] == 2
    assert by_model["claude-opus-4-7"]["failed_requests"] == 0
    assert by_model["claude-opus-4-7"]["cached_tokens"] == cached_input_tokens
    assert by_model["claude-opus-4-7"]["cache_write_tokens"] == cache_write_tokens
    assert by_model["claude-opus-4-7"]["uncached_input_tokens"] == (
        main_model_input_tokens - cached_input_tokens - cache_write_tokens
    )
    assert by_model["claude-opus-4-7"]["cache_hit_rate"] == pytest.approx(cached_input_tokens / main_model_input_tokens)
    assert by_model["claude-opus-4-7"]["total_tokens"] == 220
    assert by_model["claude-opus-4-7"]["p5_duration_ms"] == pytest.approx(1100.0)
    assert by_model["claude-opus-4-7"]["p50_duration_ms"] == pytest.approx(2000.0)
    assert by_model["claude-opus-4-7"]["p95_duration_ms"] == pytest.approx(2900.0)
    assert by_model["claude-sonnet-4-5"]["requests"] == 1
    assert by_model["claude-sonnet-4-5"]["success_rate"] == pytest.approx(0.0)
    assert by_model["claude-sonnet-4-5"]["p5_duration_ms"] == pytest.approx(5000.0)
    assert by_model["claude-sonnet-4-5"]["p50_duration_ms"] == pytest.approx(5000.0)
    assert by_model["claude-sonnet-4-5"]["p95_duration_ms"] == pytest.approx(5000.0)

    assert [(tool["tool_name"], tool["calls"]) for tool in body["by_tool"]] == [
        ("search_web", 3),
        ("resolve_users", 1),
    ]
    assert body["by_tool"][0]["success_rate"] == pytest.approx(100.0)
    assert body["by_tool"][1]["failed_calls"] == 1

    by_sub_agent = {row["sub_agent_name"]: row for row in body["by_sub_agent"]}
    assert by_sub_agent["ResearchAgent"]["calls"] == 1
    assert by_sub_agent["ResearchAgent"]["avg_duration_ms"] == pytest.approx(2000.0)
    assert by_sub_agent["ResearchAgent"]["avg_reasoning_duration_ms"] == pytest.approx(700.0)
    assert by_sub_agent["ResearchAgent"]["avg_response_duration_ms"] == pytest.approx(400.0)
    assert by_sub_agent["ResearchAgent"]["avg_nested_tool_duration_ms"] == pytest.approx(1800.0)
    assert by_sub_agent["ResearchAgent"]["avg_tool_calls_per_call"] == pytest.approx(2.0)
    assert by_sub_agent["DataAgent"]["failed_calls"] == 1
    assert by_sub_agent["DataAgent"]["success_rate"] == pytest.approx(0.0)
    assert by_sub_agent["DataAgent"]["avg_reasoning_duration_ms"] == pytest.approx(900.0)
    assert by_sub_agent["DataAgent"]["avg_response_duration_ms"] == pytest.approx(600.0)
    assert by_sub_agent["DataAgent"]["avg_nested_tool_duration_ms"] == pytest.approx(2400.0)
    assert by_sub_agent["DataAgent"]["avg_tool_calls_per_call"] == pytest.approx(1.0)

    populated_day = next(row for row in body["by_day"] if row["date"] == now.strftime("%Y-%m-%d"))
    assert populated_day["requests"] == 3
    assert populated_day["active_users"] == 2
    assert populated_day["conversations"] == 2
    assert populated_day["tool_calls"] == 4
    assert populated_day["sub_agent_calls"] == 2
    assert populated_day["failed_sub_agent_calls"] == 1
    assert populated_day["avg_sub_agent_duration_ms"] == pytest.approx(3000.0)
    assert populated_day["avg_tool_calls_per_sub_agent_call"] == pytest.approx(1.5)
    assert populated_day["feedback_thumbs_up"] == 1
    assert populated_day["feedback_thumbs_down"] == 1

    by_user = {row["user_id"]: row for row in body["by_user"]}
    assert len(body["by_user"]) == 2
    assert by_user[canonical_test_user_id("auth0|alice")]["requests"] == 2
    assert by_user[canonical_test_user_id("auth0|alice")]["tool_calls"] == 3
    assert by_user[canonical_test_user_id("auth0|alice")]["sub_agent_calls"] == 1
    assert by_user[canonical_test_user_id("auth0|alice")]["feedback_thumbs_up"] == 1
    assert by_user[canonical_test_user_id("auth0|bob")]["failed_requests"] == 1
    assert by_user[canonical_test_user_id("auth0|bob")]["failed_tool_calls"] == 1
    assert by_user[canonical_test_user_id("auth0|bob")]["failed_sub_agent_calls"] == 1
    assert by_user[canonical_test_user_id("auth0|bob")]["feedback_thumbs_down"] == 1

    by_agent = {row["agent_id"]: row for row in body["by_agent"]}
    assert len(body["by_agent"]) == 2
    assert by_agent[main_agent_id]["requests"] == 2
    assert by_agent[main_agent_id]["conversations"] == 1
    assert by_agent[main_agent_id]["tool_calls"] == 3
    assert by_agent[main_agent_id]["sub_agent_calls"] == 1
    assert by_agent[sub_agent_id]["failed_requests"] == 1
    assert by_agent[sub_agent_id]["failed_tool_calls"] == 1
    assert by_agent[sub_agent_id]["failed_sub_agent_calls"] == 1

    day_of_week = int(now.strftime("%w"))
    heatmap_bucket = next(
        bucket for bucket in body["heatmap"] if bucket["day_of_week"] == day_of_week and bucket["hour_utc"] == now.hour
    )
    assert heatmap_bucket["requests"] == 3
    assert heatmap_bucket["active_users"] == 2
    assert heatmap_bucket["tool_calls"] == 4
    assert heatmap_bucket["sub_agent_calls"] == 2


@pytest.mark.asyncio
async def test_usage_metrics_treats_completed_tool_with_empty_error_info_as_success(authed_client):
    now = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    agent_id = "usage_metrics_agent_empty_error_info"
    conversation_id = "usage_metrics_conv_empty_error_info"

    await _insert_agent(agent_id=agent_id, agent_name="Usage Metrics MainAgent")
    await _insert_conversation(
        conversation_id=conversation_id,
        user_id=canonical_test_user_id("auth0|alice"),
        agent_id=agent_id,
        created_at=now,
    )
    await _insert_part(
        conversation_id=conversation_id,
        part_type="tool_request",
        seq=1,
        tool_name="search_web",
        status="completed",
        duration_ms=100,
        started_at=now,
        error_info={},
    )

    async with authed_client as client:
        resp = await client.get("/api/v1/admin/usage/metrics?range=7d")

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["totals"]["tool_calls"] == 1
    assert body["totals"]["failed_tool_calls"] == 0
    assert body["totals"]["tool_success_rate"] == pytest.approx(100.0)
    assert len(body["by_tool"]) == 1
    tool_row = body["by_tool"][0]
    assert tool_row["tool_name"] == "search_web"
    assert tool_row["calls"] == 1
    assert tool_row["failed_calls"] == 0
    assert tool_row["success_rate"] == pytest.approx(100.0)
    assert tool_row["avg_duration_ms"] == pytest.approx(100.0)
    assert tool_row["p95_duration_ms"] == pytest.approx(100.0)


@pytest.mark.asyncio
async def test_usage_metrics_excludes_cancelled_calls_from_failure_and_success_rates(authed_client):
    now = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    agent_id = "usage_metrics_agent_cancelled_not_failed"
    conversation_id = "usage_metrics_conv_cancelled_not_failed"

    await _insert_agent(agent_id=agent_id, agent_name="Usage Metrics Cancel Agent")
    await _insert_conversation(
        conversation_id=conversation_id,
        user_id=canonical_test_user_id("auth0|alice"),
        agent_id=agent_id,
        created_at=now,
    )
    await _insert_part(
        conversation_id=conversation_id,
        part_type="tool_request",
        seq=1,
        tool_name="create_linear_issue",
        status="cancelled",
        duration_ms=300_000,
        started_at=now,
    )
    await _insert_part(
        conversation_id=conversation_id,
        part_type="tool_request",
        seq=2,
        tool_name="create_linear_issue",
        status="failed",
        duration_ms=1_200,
        started_at=now,
    )
    await _insert_part(
        conversation_id=conversation_id,
        part_type="sub_agent_request",
        seq=3,
        tool_name="ResearchAgent",
        status="cancelled",
        duration_ms=5_000,
        started_at=now,
    )

    async with authed_client as client:
        resp = await client.get("/api/v1/admin/usage/metrics?range=7d")

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["totals"]["tool_calls"] == 2
    assert body["totals"]["failed_tool_calls"] == 1
    assert body["totals"]["tool_success_rate"] == pytest.approx(0.0)
    assert body["totals"]["sub_agent_calls"] == 1
    assert body["totals"]["failed_sub_agent_calls"] == 0
    assert body["totals"]["sub_agent_success_rate"] is None

    tool_row = next(row for row in body["by_tool"] if row["tool_name"] == "create_linear_issue")
    assert tool_row["calls"] == 2
    assert tool_row["failed_calls"] == 1
    assert tool_row["success_rate"] == pytest.approx(0.0)

    sub_agent_row = next(row for row in body["by_sub_agent"] if row["sub_agent_name"] == "ResearchAgent")
    assert sub_agent_row["calls"] == 1
    assert sub_agent_row["failed_calls"] == 0
    assert sub_agent_row["success_rate"] is None


@pytest.mark.asyncio
async def test_usage_metrics_by_agent_preserves_explicit_request_agent_and_conversation_ownership(authed_client):
    now = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    main_agent_id = "usage_metrics_agent_main"
    warehouse_agent_id = "usage_metrics_agent_warehouse"
    conversation_id = "usage_metrics_conv_warehouse"

    await _insert_agent(agent_id=main_agent_id, agent_name="Usage Metrics MainAgent")
    await _insert_agent(agent_id=warehouse_agent_id, agent_name="Usage Metrics WarehouseAgent")
    await _insert_conversation(
        conversation_id=conversation_id,
        user_id=canonical_test_user_id("auth0|alice"),
        agent_id=warehouse_agent_id,
        created_at=now,
    )
    await _insert_event(
        user_id=canonical_test_user_id("auth0|alice"),
        agent_id=main_agent_id,
        agent_name="Usage Metrics MainAgent",
        conversation_id=conversation_id,
        input_tokens=50,
        output_tokens=25,
        duration_ms=500,
        created_at=now,
    )
    await _insert_part(
        conversation_id=conversation_id,
        part_type="tool_request",
        seq=1,
        tool_name="execute_sql_query",
        status="completed",
        duration_ms=250,
        started_at=now,
    )

    async with authed_client as client:
        resp = await client.get("/api/v1/admin/usage/metrics?range=7d")

    assert resp.status_code == 200, resp.text
    by_agent = {row["agent_id"]: row for row in resp.json()["by_agent"]}
    assert warehouse_agent_id in by_agent
    assert main_agent_id in by_agent
    assert by_agent[warehouse_agent_id]["agent_name"] == "Usage Metrics WarehouseAgent"
    assert by_agent[warehouse_agent_id]["requests"] == 0
    assert by_agent[warehouse_agent_id]["conversations"] == 1
    assert by_agent[warehouse_agent_id]["tool_calls"] == 1
    assert by_agent[main_agent_id]["requests"] == 1
    assert by_agent[main_agent_id]["conversations"] == 0
    assert by_agent[main_agent_id]["tool_calls"] == 0
    assert by_agent[main_agent_id]["input_tokens"] == 50
    assert by_agent[main_agent_id]["output_tokens"] == 25


@pytest.mark.asyncio
async def test_usage_metrics_by_agent_keeps_name_only_history_separate_and_excludes_embeddings(authed_client):
    """Only recorded IDs own agent spend; embeddings stay in provider totals."""
    main_agent_id = "usage_metrics_agent_main"
    await _insert_agent(agent_id=main_agent_id, agent_name="Usage Metrics MainAgent")

    await _insert_event(
        agent_id=main_agent_id, agent_name="Usage Metrics MainAgent", input_tokens=100, output_tokens=200
    )
    await _insert_event(agent_id=None, agent_name="Usage Metrics MainAgent", input_tokens=10, output_tokens=20)
    await _insert_event(
        agent_id=main_agent_id,
        agent_name="Usage Metrics MainAgent",
        model_name="text-embedding-3-small",
        total_cost_usd=0.25,
        metadata={"operation": "embedding"},
    )

    async with authed_client as client:
        resp = await client.get("/api/v1/admin/usage/metrics?range=7d")

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["totals"]["requests"] == 3
    assert body["totals"]["embedding_requests"] == 1
    assert body["totals"]["embedding_cost_usd"] == 0.25
    assert body["totals"]["embedding_cost_usd_exact"] == "0.25"
    assert len(body["by_agent"]) == 2
    agents = {row["agent_id"]: row for row in body["by_agent"]}
    assert agents[main_agent_id]["requests"] == agents[None]["requests"] == 1
    assert agents[main_agent_id]["agent_name"] == agents[None]["agent_name"] == "Usage Metrics MainAgent"
    assert agents[main_agent_id]["input_tokens"] == 100
    assert agents[main_agent_id]["output_tokens"] == 200
    assert agents[None]["input_tokens"] == 10
    assert agents[None]["output_tokens"] == 20


@pytest.mark.asyncio
async def test_usage_metrics_by_agent_buckets_main_agent_and_system_attribution(authed_client):
    """Named off-turn work stays separate from an identified turn and platform work."""
    from agentflow_core.config.agent_identity import MAIN_AGENT_NAME
    from agentflow_core.observability.usage_context import SYSTEM_USAGE_AGENT_NAME

    db = await get_database()
    main_agent = await AgentDefinitionStore(db).get_agent_by_name(MAIN_AGENT_NAME)
    if main_agent is None:
        main_agent_id = "usage_metrics_agent_platform_main"
        await _insert_agent(agent_id=main_agent_id, agent_name=MAIN_AGENT_NAME)
    else:
        main_agent_id = str(main_agent.id)

    # A real MainAgent turn row plus a name-only row from a scheduled refresh.
    await _insert_event(agent_id=main_agent_id, agent_name=MAIN_AGENT_NAME, input_tokens=100, output_tokens=200)
    await _insert_event(agent_id=None, agent_name=MAIN_AGENT_NAME, input_tokens=10, output_tokens=20)
    # Two platform rows attributed to the reserved System bucket.
    await _insert_event(agent_id=None, agent_name=SYSTEM_USAGE_AGENT_NAME, input_tokens=5, output_tokens=7)
    await _insert_event(agent_id=None, agent_name=SYSTEM_USAGE_AGENT_NAME, input_tokens=3, output_tokens=4)

    async with authed_client as client:
        resp = await client.get("/api/v1/admin/usage/metrics?range=7d")

    assert resp.status_code == 200, resp.text
    body = resp.json()
    by_identity = {(row["agent_id"], row["agent_name"]): row for row in body["by_agent"]}
    main_row = by_identity[(main_agent_id, MAIN_AGENT_NAME)]
    named_row = by_identity[(None, MAIN_AGENT_NAME)]
    assert main_row["requests"] == named_row["requests"] == 1
    assert main_row["input_tokens"] == 100
    assert main_row["output_tokens"] == 200
    assert named_row["input_tokens"] == 10
    assert named_row["output_tokens"] == 20

    by_name = {row["agent_name"]: row for row in body["by_agent"]}
    assert SYSTEM_USAGE_AGENT_NAME in by_name
    system_row = by_name[SYSTEM_USAGE_AGENT_NAME]
    assert system_row["agent_id"] is None
    assert system_row["requests"] == 2
    assert system_row["input_tokens"] == 8
    assert system_row["output_tokens"] == 11

    # System never merges into MainAgent and is never "Unattributed".
    assert "Unattributed" not in by_name
    assert "unattributed" not in by_name
    assert len(body["by_agent"]) == 3


@pytest.mark.asyncio
async def test_usage_metrics_range_filter_applies_to_operational_sources(authed_client):
    now = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    recent = now - timedelta(days=3)
    old = now - timedelta(days=40)
    agent_id = "usage_metrics_agent_main"
    recent_conv_id = "usage_metrics_conv_recent"
    old_conv_id = "usage_metrics_conv_old"

    await _insert_agent(agent_id=agent_id, agent_name="Usage Metrics MainAgent")
    await _insert_conversation(
        conversation_id=recent_conv_id,
        user_id=canonical_test_user_id("auth0|alice"),
        agent_id=agent_id,
        created_at=recent,
    )
    await _insert_conversation(
        conversation_id=old_conv_id,
        user_id=canonical_test_user_id("auth0|old"),
        agent_id=agent_id,
        created_at=old,
    )
    await _insert_event(user_id=canonical_test_user_id("auth0|alice"), agent_id=agent_id, created_at=recent)
    await _insert_event(
        user_id=canonical_test_user_id("auth0|old"), agent_id=agent_id, created_at=old, provider="bedrock"
    )
    await _insert_part(
        conversation_id=recent_conv_id,
        part_type="tool_request",
        seq=1,
        tool_name="search_web",
        started_at=recent,
    )
    await _insert_part(
        conversation_id=recent_conv_id,
        part_type="sub_agent_request",
        seq=2,
        tool_name="ResearchAgent",
        started_at=recent,
    )
    await _insert_part(
        conversation_id=old_conv_id,
        part_type="tool_request",
        seq=1,
        tool_name="search_web",
        started_at=old,
    )
    await _insert_part(
        conversation_id=old_conv_id,
        part_type="sub_agent_request",
        seq=2,
        tool_name="ResearchAgent",
        started_at=old,
    )
    await _insert_part(
        conversation_id=recent_conv_id,
        part_type="agent_text",
        seq=3,
        feedback="thumbs_up",
        feedback_updated_at=recent,
        started_at=recent,
    )
    await _insert_part(
        conversation_id=old_conv_id,
        part_type="agent_text",
        seq=3,
        feedback="thumbs_down",
        feedback_updated_at=old,
        started_at=old,
    )

    async with authed_client as client:
        recent_resp = await client.get("/api/v1/admin/usage/metrics?range=7d")
        all_resp = await client.get("/api/v1/admin/usage/metrics?range=all")

    assert recent_resp.status_code == 200, recent_resp.text
    assert all_resp.status_code == 200, all_resp.text
    recent_totals = recent_resp.json()["totals"]
    all_totals = all_resp.json()["totals"]
    assert recent_totals["requests"] == 1
    assert recent_totals["conversations"] == 1
    assert recent_totals["tool_calls"] == 1
    assert recent_totals["sub_agent_calls"] == 1
    assert recent_totals["feedback_total"] == 1
    assert all_totals["requests"] == 2
    assert all_totals["conversations"] == 2
    assert all_totals["tool_calls"] == 2
    assert all_totals["sub_agent_calls"] == 2
    assert all_totals["feedback_total"] == 2
    recent_counts = {recent.date().isoformat(): 1}
    all_counts = {**recent_counts, old.date().isoformat(): 1}
    for key in ("by_tool", "by_sub_agent"):
        assert [row["daily_counts"] for row in recent_resp.json()[key]] == [recent_counts]
        assert [row["daily_counts"] for row in all_resp.json()[key]] == [all_counts]
    assert {row["provider"]: row["daily_counts"] for row in recent_resp.json()["by_model"]} == {
        "anthropic": recent_counts
    }
    assert {row["provider"]: row["daily_counts"] for row in all_resp.json()["by_model"]} == {
        "anthropic": recent_counts,
        "bedrock": {old.date().isoformat(): 1},
    }


@pytest.mark.asyncio
async def test_usage_metrics_sub_agent_nested_rollups_are_conversation_scoped(authed_client):
    now = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    agent_id = "usage_metrics_agent_main"
    owning_conv_id = "usage_metrics_conv_scoped_owner"
    other_conv_id = "usage_metrics_conv_scoped_other"

    await _insert_agent(agent_id=agent_id, agent_name="Usage Metrics MainAgent")
    await _insert_conversation(
        conversation_id=owning_conv_id,
        user_id=canonical_test_user_id("auth0|alice"),
        agent_id=agent_id,
        created_at=now - timedelta(days=8),
    )
    await _insert_conversation(
        conversation_id=other_conv_id,
        user_id=canonical_test_user_id("auth0|bob"),
        agent_id=agent_id,
        created_at=now,
    )
    await _insert_part(
        conversation_id=owning_conv_id,
        part_type="sub_agent_request",
        seq=1,
        call_id="usage_metrics_shared_sub_call",
        tool_name="Research",
        duration_ms=1000,
        started_at=now,
    )
    await _insert_part(
        conversation_id=owning_conv_id,
        part_type="tool_request",
        seq=2,
        parent_call_id="usage_metrics_shared_sub_call",
        tool_name="nested_search",
        duration_ms=200,
        started_at=now,
    )
    await _insert_part(
        conversation_id=other_conv_id,
        part_type="tool_request",
        seq=1,
        parent_call_id="usage_metrics_shared_sub_call",
        tool_name="unrelated_collision",
        duration_ms=800,
        started_at=now,
    )

    # Invocation metrics belong to the parent's start-day cohort, including
    # children that execute after midnight. Cutting those children would make
    # the previous cohort look cheaper merely because it crosses a boundary.
    since = usage_endpoints._resolve_since("7d", now)
    await _insert_part(
        conversation_id=owning_conv_id,
        part_type="sub_agent_request",
        seq=3,
        call_id="previous_window_sub_call",
        tool_name="Research",
        duration_ms=5000,
        started_at=since - timedelta(seconds=1),
    )
    await _insert_part(
        conversation_id=owning_conv_id,
        part_type="tool_request",
        seq=4,
        parent_call_id="previous_window_sub_call",
        tool_name="nested_search",
        duration_ms=200,
        started_at=since + timedelta(seconds=1),
    )
    async with authed_client as client:
        resp = await client.get("/api/v1/admin/usage/metrics?range=7d")
        deferred = await client.get(
            "/api/v1/admin/usage/metrics/comparison", params={"range": "7d", "since": since.isoformat()}
        )
    assert deferred.status_code == 200, deferred.text
    comparison = deferred.json()["comparison"]
    assert comparison["sub_agent_calls_percent_change"] == 0
    assert comparison["avg_tool_calls_per_sub_agent_call_percent_change"] == 0
    assert comparison["avg_sub_agent_nested_tool_duration_ms_percent_change"] == 0

    assert resp.status_code == 200, resp.text
    sub_agent = resp.json()["by_sub_agent"][0]
    assert sub_agent["sub_agent_name"] == "Research"
    assert sub_agent["avg_tool_calls_per_call"] == pytest.approx(1.0)
    assert sub_agent["avg_nested_tool_duration_ms"] == pytest.approx(200.0)


@pytest.mark.asyncio
async def test_usage_metrics_by_sub_agent_respects_top_limit(authed_client):
    now = datetime.now(timezone.utc)
    agent_id = "usage_metrics_agent_sub_agent_limit"
    conversation_id = "usage_metrics_conv_sub_agent_limit"
    await _insert_agent(agent_id=agent_id, agent_name="Sub-agent Limit Agent")
    await _insert_conversation(
        conversation_id=conversation_id,
        user_id=canonical_test_user_id("auth0|alice"),
        agent_id=agent_id,
        created_at=now,
    )
    for idx in range(11):
        await _insert_part(
            conversation_id=conversation_id,
            part_type="sub_agent_request",
            seq=idx,
            call_id=f"usage_metrics_sub_agent_limit_{idx}",
            tool_name=f"SubAgent{idx:02d}",
            duration_ms=100 + idx,
            started_at=now,
        )

    async with authed_client as client:
        resp = await client.get("/api/v1/admin/usage/metrics?range=7d&top_limit=10")

    assert resp.status_code == 200, resp.text
    names = [row["sub_agent_name"] for row in resp.json()["by_sub_agent"]]
    assert len(names) == 10
    assert "SubAgent00" in names
    assert "SubAgent10" not in names


@pytest.mark.asyncio
@pytest.mark.parametrize("entity_count", [1, 11])
@pytest.mark.parametrize(
    ("breakdown", "identity", "part_type"),
    [
        ("by_model", "model", None),
        ("by_tool", "tool_name", "tool_request"),
        ("by_sub_agent", "sub_agent_name", "sub_agent_request"),
    ],
)
async def test_usage_metrics_entity_history_respects_ranking_utc_days_and_query_budget(
    authed_client, entity_count, breakdown, identity, part_type
):
    # Both timestamps have a different local date from their UTC date, with a
    # zero-activity UTC day between them that must stay absent from sparse maps.
    now = (datetime.now(timezone.utc) - timedelta(days=4)).replace(hour=23, minute=30, second=0, microsecond=0)
    later = (now + timedelta(days=1, hours=2)).astimezone(timezone(timedelta(hours=-5)))
    now = now.astimezone(timezone(timedelta(hours=2)))
    agent_id = "usage_metrics_agent_entity_limit"
    conversation_id = "usage_metrics_conv_entity_limit"
    await _insert_agent(agent_id=agent_id, agent_name="Entity Limit Agent")
    await _insert_conversation(
        conversation_id=conversation_id,
        user_id=canonical_test_user_id("auth0|alice"),
        agent_id=agent_id,
        created_at=now,
    )
    leader = min(8, entity_count - 1)
    for seq, (idx, timestamp) in enumerate([*((idx, now) for idx in range(entity_count)), (leader, later)]):
        if part_type is None:
            await _insert_event(agent_id=agent_id, model_name=f"Entity{idx:02d}", created_at=timestamp)
        else:
            await _insert_part(
                conversation_id=conversation_id,
                part_type=part_type,
                seq=seq,
                tool_name=f"Entity{idx:02d}",
                started_at=timestamp,
            )

    db = await get_database()
    statements = 0

    def capture(*_args):
        nonlocal statements
        statements += 1

    sa.event.listen(db.engine.sync_engine, "before_cursor_execute", capture)
    try:
        async with authed_client as client:
            resp = await client.get("/api/v1/admin/usage/metrics?range=7d&top_limit=10")
    finally:
        sa.event.remove(db.engine.sync_engine, "before_cursor_execute", capture)

    assert resp.status_code == 200, resp.text
    assert statements == 18  # Same 17 bulk metrics reads plus one batched principal display read.
    day = now.astimezone(timezone.utc).date().isoformat()
    later_day = later.astimezone(timezone.utc).date().isoformat()
    rows = resp.json()[breakdown]
    assert [row[identity] for row in rows] == [
        f"Entity{leader:02d}",
        *(f"Entity{idx:02d}" for idx in range(min(entity_count, 10)) if idx != leader),
    ]
    assert [row["daily_counts"] for row in rows] == [
        {day: 1, later_day: 1},
        *[{day: 1}] * min(entity_count - 1, 4),
        *[None] * max(0, min(entity_count, 10) - 5),
    ]
    volume = "requests" if part_type is None else "calls"
    assert [row[volume] for row in rows] == [2, *[1] * (min(entity_count, 10) - 1)]


@pytest.mark.asyncio
async def test_skill_usage_separates_operations_files_outcomes_and_paginates(authed_client):
    """A load attempt must not become a read when it failed, was denied, or only searched/listed."""
    from agentflow_core.database.migration_models import ConversationPart
    from agentflow_core.execution_contract import EXECUTION_RESPONSE_PART_ID_SUFFIX

    now = datetime.now(timezone.utc)
    conversation = f"skill-usage-{uuid.uuid4().hex}"
    agent = "usage_metrics_agent_skill"
    await _insert_agent(agent_id=agent, agent_name="Skill usage")
    await _insert_conversation(
        conversation_id=conversation, user_id=canonical_test_user_id("skill-admin"), agent_id=agent, created_at=now
    )
    parts = []
    cases = [
        ({"skill_name": "brand"}, "completed", None),
        ({"skill_name": "brand", "file_path": "references/voice.md"}, "completed", None),
        ({"skill_name": "brand", "file_path": "references/voice.md"}, "failed", None),
        ({"skill_name": "brand", "action": "list", "file_path": "references"}, "completed", None),
        ({"skill_name": "brand", "action": "search", "query": "voice"}, "completed", None),
        ({"skill_name": "brand", "action": "search", "query": "voice"}, "failed", None),
        ({"skill_name": "brand"}, "cancelled", None),
        ({"skill_name": "brand"}, "running", None),
        ({"skill_name": "brand"}, "completed", {"executed": False}),
        ({"skill_name": "removed-skill"}, "completed", None),
        ({}, "failed", None),
    ]
    for index, (inputs, status, output) in enumerate(cases):
        part_id = f"skill-request-{uuid.uuid4().hex}"
        parts.append(
            ConversationPart(
                id=part_id,
                conversation_id=conversation,
                seq=index * 2,
                part_type="tool_request",
                tool_name="load_skill",
                input_data=inputs,
                status=status,
                started_at=_naive_utc(now),
            )
        )
        if output is not None:
            parts.append(
                ConversationPart(
                    id=part_id + EXECUTION_RESPONSE_PART_ID_SUFFIX,
                    conversation_id=conversation,
                    seq=index * 2 + 1,
                    part_type="tool_response",
                    tool_name="load_skill",
                    output_data=output,
                    status="completed",
                    started_at=_naive_utc(now),
                )
            )
    parts.extend(
        [
            ConversationPart(
                id=uuid.uuid4().hex,
                conversation_id=conversation,
                seq=100,
                part_type="tool_request",
                tool_name="load_skill",
                input_data={"skill_name": "old"},
                status="completed",
                started_at=_naive_utc(now - timedelta(days=40)),
            ),
            ConversationPart(
                id=uuid.uuid4().hex,
                conversation_id=conversation,
                seq=101,
                part_type="tool_request",
                tool_name="different_tool",
                input_data={"skill_name": "other"},
                status="completed",
                started_at=_naive_utc(now),
            ),
        ]
    )
    db = await get_database()
    async with db.async_session_factory() as session:
        session.add_all(parts)
        await session.commit()
    # The count stays one SQL round trip for both one bundle and all file rows.
    from sqlalchemy import event

    statements = []

    def record_statement(_conn, _cursor, statement, _params, _context, _many):
        if "WITH skill_calls AS" in statement:
            statements.append(statement)

    event.listen(db.engine.sync_engine, "before_cursor_execute", record_statement)
    try:
        async with authed_client as client:
            response = await client.get("/api/v1/admin/usage/metrics/skills", params={"range": "30d", "limit": 1})
            assert response.status_code == 200, response.text
            assert response.json()["has_more"] is True
            assert response.json()["next_cursor"] is not None
            assert response.json()["rows"] == [
                {
                    "skill_name": "brand",
                    "file_path": None,
                    "calls": 9,
                    "successful_reads": 2,
                    "failed_calls": 2,
                    "listings": 1,
                    "searches": 1,
                    "other_calls": 3,
                }
            ]
            files = await client.get(
                "/api/v1/admin/usage/metrics/skills", params={"range": "30d", "skill_name": "brand"}
            )
            assert files.status_code == 200, files.text
            assert files.json()["rows"] == [
                {
                    "skill_name": "brand",
                    "file_path": "SKILL.md",
                    "calls": 4,
                    "successful_reads": 1,
                    "failed_calls": 0,
                    "listings": 0,
                    "searches": 0,
                    "other_calls": 3,
                },
                {
                    "skill_name": "brand",
                    "file_path": "references/voice.md",
                    "calls": 2,
                    "successful_reads": 1,
                    "failed_calls": 1,
                    "listings": 0,
                    "searches": 0,
                    "other_calls": 0,
                },
            ]
            # The cursor resumes after the first page's last row; unnamed attempts rank after named ones on a tie.
            rest = await client.get(
                "/api/v1/admin/usage/metrics/skills",
                params={"range": "30d", "cursor": response.json()["next_cursor"]},
            )
            assert rest.status_code == 200, rest.text
            assert [(row["skill_name"], row["failed_calls"]) for row in rest.json()["rows"]] == [
                ("removed-skill", 0),
                (None, 1),
            ]
            assert rest.json()["has_more"] is False
            assert rest.json()["next_cursor"] is None
            # The SPA's offset pages are served for one release (ES-1039) and match the cursor pages.
            legacy = await client.get("/api/v1/admin/usage/metrics/skills", params={"range": "30d", "offset": 1})
            assert legacy.status_code == 200, legacy.text
            assert legacy.json()["rows"] == rest.json()["rows"]
            both = await client.get(
                "/api/v1/admin/usage/metrics/skills",
                params={"range": "30d", "offset": 1, "cursor": response.json()["next_cursor"]},
            )
            assert both.status_code == 400, both.text
            # A cursor is bound to its listing: another range or skill filter rejects it.
            foreign = await client.get(
                "/api/v1/admin/usage/metrics/skills",
                params={"range": "7d", "cursor": response.json()["next_cursor"]},
            )
            assert foreign.status_code == 400, foreign.text
            empty = await client.get(
                "/api/v1/admin/usage/metrics/skills", params={"range": "30d", "skill_name": "missing"}
            )
            assert empty.json()["rows"] == []
            assert empty.json()["has_more"] is False
        assert len(statements) == 5  # neither the foreign cursor nor offset-with-cursor reaches the database
    finally:
        event.remove(db.engine.sync_engine, "before_cursor_execute", record_statement)


@pytest.mark.usefixtures("restored_budget_contributions")
@pytest.mark.asyncio
async def test_skill_usage_preserves_reporting_scope_and_rejects_invalid_requests(
    app_dependency_overrides, authed_client, monkeypatch
):
    from agentflow_core.database.migration_models import ConversationPart

    now = datetime.now(timezone.utc)
    agent = "usage_metrics_agent_skill_scope"
    await _insert_agent(agent_id=agent, agent_name="Scoped skills")
    subject = BudgetSubject(provider="fabrikam", subjectType="account", subjectId="selected")
    context = BudgetContext(provider="fabrikam", funderSubject=subject, attributionSubject=subject)
    selected_partition = canonical_scope_partition(
        TENANT, [{"provider": "fabrikam", "scopeType": "account", "scopeId": "selected"}]
    )
    other_partition = canonical_scope_partition(
        TENANT, [{"provider": "fabrikam", "scopeType": "account", "scopeId": "other"}]
    )
    entitlement = BudgetReportingEntitlement.for_attribution_subjects(
        (subject,),
        conversation_scope_partition_keys=(selected_partition,),
    )

    async def selected_entitlement(**_request):
        return entitlement

    register_budget_reporting_entitlement_provider(selected_entitlement)
    app_dependency_overrides[usage_endpoints.resolve_scoped_budget_principal] = lambda: authenticated_principal_fixture(
        user_id=canonical_test_user_id("auth0|tenant-admin"),
        tenant_name=TENANT,
        token_scopes=["agentflow:admin"],
    ).model_copy(update={"runtime_budget_context": context})
    db = await get_database()
    for partition in (selected_partition, other_partition):
        conversation = f"skill-scope-{uuid.uuid4().hex}"
        await _insert_conversation(
            conversation_id=conversation,
            user_id=canonical_test_user_id("skill-admin"),
            agent_id=agent,
            created_at=now,
            partition=partition,
        )
        async with db.async_session_factory() as session:
            session.add(
                ConversationPart(
                    id=uuid.uuid4().hex,
                    conversation_id=conversation,
                    seq=1,
                    part_type="tool_request",
                    tool_name="load_skill",
                    input_data={"skill_name": "brand"},
                    status="completed",
                    started_at=_naive_utc(now),
                )
            )
            await session.commit()
    async with authed_client as client:
        response = await client.get("/api/v1/admin/usage/metrics/skills")
        assert response.status_code == 200, response.text
        assert response.json()["rows"][0]["successful_reads"] == 1
        for params in ({"range": "bad"}, {"limit": 101}, {"offset": -1}, {"offset": 100_001}, {"skill_name": ""}):
            invalid = await client.get("/api/v1/admin/usage/metrics/skills", params=params)
            assert invalid.status_code == 422, invalid.text


@pytest.mark.asyncio
async def test_execution_classification_uses_sparse_index_instead_of_response_payloads():
    """Large successful results must not be read again merely to count tool success."""
    now = datetime.now(timezone.utc)
    agent = "usage_metrics_agent_sparse_outcomes"
    conversation = f"usage-sparse-{uuid.uuid4().hex}"
    await _insert_agent(agent_id=agent, agent_name="Sparse outcomes")
    await _insert_conversation(
        conversation_id=conversation,
        user_id=canonical_test_user_id("sparse-outcomes"),
        agent_id=agent,
        created_at=now,
    )
    db = await get_database()
    async with db.async_session_factory() as session:
        for size in (1, 1000):
            await session.execute(sa.text("DELETE FROM conversation_parts"))
            await session.execute(
                sa.text("""
                INSERT INTO conversation_parts
                    (id, conversation_id, part_type, seq, tool_name, status, started_at, output_data)
                SELECT 'sparse-' || n, :conversation, 'tool_request', n, 'search',
                       'completed', CAST(:now AS timestamp), NULL
                FROM generate_series(1, :size) n
                UNION ALL
                SELECT 'sparse-' || n || '__response', :conversation, 'tool_response', n + :size,
                       'search', 'completed', CAST(:now AS timestamp),
                       jsonb_build_object('executed', n % 10 <> 0, 'payload', repeat(md5(n::text), 1024))
                FROM generate_series(1, :size) n
            """),
                {"conversation": conversation, "size": size, "now": _naive_utc(now)},
            )
            await session.execute(sa.text("ANALYZE conversation_parts"))
            query = sa.text(
                f"WITH {usage_metric_queries._tool_call_rows_cte()} SELECT sum(is_successful) FROM tool_call_rows"
            )
            params = {"history_since": _naive_utc(now - timedelta(days=1))}
            assert (await session.execute(query, params)).scalar_one() == size - size // 10
            if size == 1000:
                plan = (
                    await session.execute(
                        sa.text("EXPLAIN (ANALYZE, FORMAT JSON) " + str(query)),
                        params,
                    )
                ).scalar_one()
                if isinstance(plan, str):
                    plan = json.loads(plan)

                def outcome_scans(node):
                    if node.get("Alias") == "unexecuted_response":
                        yield node
                    for child in node.get("Plans", []):
                        yield from outcome_scans(child)

                scans = list(outcome_scans(plan[0]["Plan"]))
                assert scans, plan
                assert all(scan.get("Index Name") == "idx_cp_unexecuted_response" for scan in scans), plan
        await session.rollback()
