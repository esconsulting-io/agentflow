"""Integration tests for ``GET /api/v1/admin/usage/summary``.

Exercises the endpoint end-to-end against a real tenant Postgres:

- Aggregates ``llm_usage_events`` into totals + per-day/model/user/agent
  breakdowns with correct sums and ordering.
- Range filter honours the window lower bound and ``all`` returns every
  row.
- Empty-state returns zeros, not nulls.
- Tenant scoping: events attributed to a different tenant do not leak
  into the caller's rollup.
- Durable usage rows drive displayed cost; reservation counters stay out of the
  customer-facing summary contract.

Each test runs against its own migrated PostgreSQL database. Cap mutation tests
also use the real Redis admission authority.
"""

from __future__ import annotations

import asyncio
import csv
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import io
import json
import os
import sys
import uuid

from alembic import command
from fastapi import HTTPException
from httpx import ASGITransport, AsyncClient, MockTransport, Response
import pytest
import sqlalchemy as sa

from agentflow_core.app.asgi import app
from agentflow_core.app.endpoints import usage as usage_endpoints
from agentflow_core.app.middleware.auth import get_current_user
from agentflow_core.billing.usage_adjustments import LlmUsageAdjustment, insert_llm_usage_adjustment_in_session
from agentflow_core.config.settings import LLM_BUDGET_PER_TENANT
from agentflow_core.database.connection import get_database, tenant_context
from agentflow_core.database.outbox_contract import HANDLER_RECORD_LLM_USAGE
from agentflow_core.database.tenant_provisioning import TenantProvisioner
from agentflow_core.llm import counter_redis
from agentflow_core.llm.billing.pricing import compute_cost
from agentflow_core.workers.outbox_handlers import _record_llm_usage
from tests.fixtures.budget_contributions import restored_budget_contributions  # noqa: F401 - pytest fixture
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id
from tests.fixtures.process_settings import configure_process_settings
from tests.integration.api.canonical_usage_columns import (
    CANONICAL_USAGE_COLUMNS_SQL,
    CANONICAL_USAGE_VALUES_SQL,
    canonical_usage_params,
    canonical_usage_payload_fields,
    seed_settled_reporting_attempt,
)
from tests.utils.known_usage_costs import (
    KNOWN_EXPECTED_QUERY_COSTS,
    KNOWN_PRICE_MODEL,
    KNOWN_TOTAL_COST_USD,
    KNOWN_TOTAL_INPUT_TOKENS,
    KNOWN_TOTAL_OUTPUT_TOKENS,
    KNOWN_TOTAL_TOKENS,
    KNOWN_USAGE_QUERIES,
    install_known_price_model,
)

TENANT = os.getenv("TENANT", "")
OTHER_TENANT = "other-tenant"
_CONFIGURED_REDIS_URL = os.getenv("REDIS_URL")

pytestmark = [
    pytest.mark.integration,
]

SUMMARY_TOTALS_INTERNAL_FIELDS = ("provider_event_cost_usd",)
SUMMARY_BUDGET_INTERNAL_FIELDS = (
    "provider_monthly_cost_usd",
    "live_enforcement_counter_usd",
    "enforcement_drift_usd",
    "monthly_spend_usd",
    "current_spend_usd",
    "live_monthly_spend_usd",
    "monthly_spend_source",
)
SUMMARY_USER_INTERNAL_FIELDS = (
    "provider_monthly_cost_usd",
    "live_enforcement_counter_usd",
    "monthly_enforcement_drift_usd",
    "monthly_spend_usd",
    "current_spend_usd",
    "live_monthly_spend_usd",
    "monthly_spend_source",
)
_EXECUTION_CHARGE_CONSTRAINT = "llm_usage_events_execution_charge_envelope_check"


@pytest.fixture(autouse=True)
def _use_real_budget_redis(clean_test_environment, monkeypatch):
    if _CONFIGURED_REDIS_URL:
        monkeypatch.setattr(counter_redis, "REDIS_URL", _CONFIGURED_REDIS_URL)
        # Drop clients built before the URL was set so the next counter lookup connects to the real Redis.
        counter_redis.counter_clients.reset()


def _assert_absent(payload: dict[str, object], fields: tuple[str, ...]) -> None:
    for field in fields:
        assert field not in payload


def _json_with_exact_money(response):
    payload = response.json()

    def _decode(value: object) -> None:
        if isinstance(value, dict):
            for key, child in list(value.items()):
                if key.endswith("_usd_exact") and child is not None:
                    legacy_key = key.removesuffix("_exact")
                    assert isinstance(value[legacy_key], (int, float)), f"{legacy_key} must remain a JSON number"
                    assert isinstance(child, str), f"{key} must be an exact decimal string"
                    value[legacy_key] = Decimal(child)
                _decode(child)
        elif isinstance(value, list):
            for child in value:
                _decode(child)

    _decode(payload)
    return payload


@pytest.mark.asyncio
async def test_usage_summary_preserves_exact_cost_alongside_legacy_number(authed_client):
    exact_cost = Decimal("0.1234567891234567890123456789")
    await _insert_event(total_cost_usd=exact_cost)

    async with authed_client as client:
        response = await client.get("/api/v1/admin/usage/summary?range=7d")

    assert response.status_code == 200, response.text
    totals = response.json()["totals"]
    assert isinstance(totals["cost_usd"], float)
    assert totals["cost_usd_exact"] == str(exact_cost)
    assert f'"cost_usd_exact":"{exact_cost}"' in response.text


@pytest.mark.asyncio
@pytest.mark.parametrize("event_count", [1, 200])
async def test_summary_uses_one_read_snapshot_at_any_event_count(authed_client, event_count):
    for _ in range(event_count):
        await _insert_event(total_cost_usd=Decimal("0.000000001"))
    statements = []

    def capture(_conn, _cursor, statement, _params, _context, _many):
        if "usage_rows" in statement:
            statements.append(statement)

    sa.event.listen(sa.engine.Engine, "before_cursor_execute", capture)
    try:
        async with authed_client as client:
            response = await client.get("/api/v1/admin/usage/summary?range=7d")
    finally:
        sa.event.remove(sa.engine.Engine, "before_cursor_execute", capture)
    assert response.status_code == 200, response.text
    assert response.json()["totals"]["requests"] == event_count
    assert Decimal(response.json()["totals"]["cost_usd_exact"]) == event_count * Decimal("0.000000001")
    assert len(statements) == 1


@pytest.mark.asyncio
async def test_scoped_breakdown_limit_keeps_total_and_most_expensive_groups(authed_client):
    from agentflow_core.billing.scoped_usage_summary import load_scoped_usage_summary
    from agentflow_core.budget.contributions import BudgetReportingEntitlement
    from agentflow_core.plugins.budget_context import BudgetContext, BudgetSubject

    now = datetime.now(timezone.utc)
    subject = BudgetSubject(provider="test-extension", subject_type="account", subject_id="a")
    context = BudgetContext(provider="test-extension", funder_subject=subject, attribution_subject=subject)
    for index in range(501):
        await _insert_event(
            created_at=now,
            user_id=f"user-{index:04d}",
            total_cost_usd=Decimal("1000") if index == 500 else Decimal("1"),
            budget_context=context,
        )
    db = await get_database()
    async with db.async_session_factory() as session:
        rollups, _, funded = await load_scoped_usage_summary(
            session,
            tenant=TENANT,
            since=now.date(),
            now=now,
            entitlement=BudgetReportingEntitlement.for_attribution_subjects((subject,)),
            context=context,
        )
    assert len(rollups) == 500
    assert rollups[0].rollup_schema == "total"
    assert rollups[0].total_cost_usd == funded == Decimal("1500")
    users = {dict(row.dimensions)["user_id"]: row for row in rollups if row.rollup_schema == "user"}
    assert users["user-0500"].total_cost_usd == Decimal("1000")
    costs = [row.total_cost_usd for row in rollups[1:]]
    assert costs == sorted(costs, reverse=True)


_CACHE_URL = "/api/v1/admin/usage/cache-reports?range=7d"


@pytest.fixture
def cache_directory(monkeypatch, app_dependency_overrides):
    from agentflow_core.app.endpoints import cache_reports
    from agentflow_core.app.middleware.auth import get_current_principal
    from agentflow_core.budget.providers import tenant_budget_context
    from agentflow_core.plugins.budget_context import BudgetLineageRef
    from agentflow_core.plugins.contracts import ScopeOption, ScopePath, ScopeRef
    from agentflow_core.plugins.registry import plugin_registry

    class Directory:
        def select(self, provider, *levels):
            configure_process_settings(monkeypatch, AGENTFLOW_SCOPE_RESOLVER_PROVIDER=provider)
            segments = []
            for level, key in levels:
                ref = ScopeRef(provider=provider, scope_type=level, scope_id=key)
                segments.append(
                    ScopeOption(ref=ref, display_name=key, parent_ref=segments[-1].ref if segments else None)
                )
            self.path = ScopePath(segments=tuple(segments))
            leaf = self.path.leaf
            return {
                "x-agentflow-scope-provider": provider,
                "x-agentflow-scope-type": leaf.scope_type,
                "x-agentflow-scope-id": leaf.scope_id,
            }

        async def resolve_scope_path(self, *, principal, scope):
            return self.path if scope == self.path.leaf else None

        async def context(self, *, principal, tenant_name, scope_path):
            assert tenant_name == TENANT and scope_path == self.path
            lineage = tuple(
                BudgetLineageRef(provider=s.ref.provider, subjectType=s.ref.scope_type, subjectId=s.ref.scope_id)
                for s in scope_path.segments
            )
            return tenant_budget_context(tenant_name).model_copy(update={"reporting_lineage": lineage})

    directory = Directory()
    monkeypatch.setattr(plugin_registry, "get_scope_resolver", lambda _provider: directory)
    app_dependency_overrides[get_current_principal] = lambda: authenticated_principal_fixture(
        user_id=canonical_test_user_id("auth0|tenant-admin"),
        email="admin@example.com",
        tenant_name=TENANT,
        token_scopes=["agentflow:admin"],
    )
    _freeze_usage_summary_clock(monkeypatch, datetime(2026, 9, 20, 12, 30, tzinfo=timezone.utc))
    monkeypatch.setattr(cache_reports, "datetime", usage_endpoints.datetime)
    return directory


@pytest.mark.usefixtures("restored_budget_contributions")
async def test_scoped_cache_recording_and_access_before_reads(cache_directory, authed_client, app_dependency_overrides):
    from agentflow_core.app.middleware.auth import get_current_principal
    from agentflow_core.budget.providers import tenant_budget_context
    from agentflow_core.extensions import register_budget_primary_context_provider, register_scoped_cache_coverage
    from tests.fixtures.query_budget import measure_queries

    db = await get_database()
    headers = cache_directory.select("places", ("region", "west"))
    now = usage_endpoints.datetime.now(timezone.utc)
    async with authed_client as client:

        async def read(expected, selected=headers):
            with measure_queries(db.engine.sync_engine) as budget:
                response = await client.get(_CACHE_URL, headers=selected)
            assert response.status_code == expected, response.text
            assert not budget.statements
            assert response.headers["cache-control"] == "private, no-store"
            return response.json()

        assert await read(200) == {"status": "not_recorded", "reason": "undeclared", "covered_since": None}
        register_scoped_cache_coverage("places", recorded_since=now.date())
        missing = {"status": "not_recorded", "reason": "incompatible", "covered_since": now.date().isoformat()}
        assert await read(200) == missing
        calls = []

        async def provider(**kwargs):
            calls.append(kwargs["scope_path"])
            context = await cache_directory.context(**kwargs)
            if mode == "wrong":
                return context.model_copy(
                    update={"attribution_subject": tenant_budget_context("other").effective_attribution_subject}
                )
            if mode == "missing":
                return context.model_copy(update={"reporting_lineage": ()})
            if mode == "timeout":
                raise TimeoutError
            raise RuntimeError("private")

        register_budget_primary_context_provider(provider)
        for mode in ("missing", "wrong"):
            assert await read(200) == missing, mode
        mode = "error"
        assert (await read(503))["code"] == "budget_scope_unavailable"
        mode = "timeout"
        assert (await read(504))["code"] == "cost_report_timeout"
        await read(403, {})
        await read(403, {**headers, "x-agentflow-scope-id": "other"})
        await read(
            403, {**headers, "x-agentflow-scope-path": '[{"provider":"places","scopeType":"region","scopeId":"other"}]'}
        )
        app_dependency_overrides[get_current_principal] = lambda: authenticated_principal_fixture(
            user_id=canonical_test_user_id("member"), email="member@example.com", tenant_name=TENANT, token_scopes=[]
        )
        await read(403)
        assert len(calls) == 4


@pytest.mark.usefixtures("restored_budget_contributions")
async def test_scoped_cache_coverage_and_zero(cache_directory, authed_client):
    from agentflow_core.billing.usage_summary import refresh_usage_summary_hour
    from agentflow_core.extensions import AgentFlowAPI
    from tests.fixtures.query_budget import measure_queries

    now = usage_endpoints.datetime.now(timezone.utc)
    af = AgentFlowAPI()
    af.budgets.primary_context_provider(cache_directory.context)
    af.budgets.scoped_cache_coverage("later", recorded_since=(now + timedelta(days=1)).date())
    af.budgets.scoped_cache_coverage("places", recorded_since=(now - timedelta(days=1)).date())
    db = await get_database()
    async with authed_client as client:
        later = cache_directory.select("later", ("region", "west"))
        response = await client.get(_CACHE_URL, headers=later)
        assert response.json() == {"status": "not_recorded", "reason": "future", "covered_since": "2026-09-21"}
        region = ("region", "west")
        plant = ("plant", "lyon")
        headers = cache_directory.select("places", region, plant)
        context = await cache_directory.context(principal=None, tenant_name=TENANT, scope_path=cache_directory.path)
        await _insert_event(created_at=now - timedelta(days=1), cached_tokens=17, budget_context=context)
        response = await client.get(_CACHE_URL, headers=headers)
        assert response.status_code == 503, response.text
        assert response.json()["code"] == "usage_summary_refreshing"
        assert response.headers["retry-after"] == "30"
        await _prepare_closed_days()
        async with db.async_session_factory() as session, session.begin():
            await refresh_usage_summary_hour(session, tenant=TENANT, now=now)
        for path, count in [((region,), 1), ((region, plant), 1), ((region, ("plant", "empty")), 0)]:
            headers = cache_directory.select("places", *path)
            with measure_queries(db.engine.sync_engine) as budget:
                response = await client.get(_CACHE_URL, headers=headers)
            assert response.status_code == 200, response.text
            assert len(budget.statements) == 1
            assert response.headers["cache-control"] == "private, no-store"
            report = response.json()
            assert report["totals"]["requests"] == count
            assert report["totals"]["cached_tokens"] == 17 * count
            assert report["coverage_limited"] and report["since"] == "2026-09-19"
            assert [day["date"] for day in report["by_day"]] == ["2026-09-19", "2026-09-20"]


@pytest.mark.usefixtures("restored_budget_contributions")
async def test_cache_report_filters_each_bucket_and_comparison_by_recorded_scope(
    authed_client, monkeypatch, cache_directory
):
    from agentflow_core.billing.scoped_cache_report import load_scoped_cache_report
    from agentflow_core.billing.scoped_usage_summary import ReportingCoverageUnavailable
    from agentflow_core.billing.usage_summary import refresh_usage_summary_hour
    from agentflow_core.budget.providers import tenant_budget_context
    from agentflow_core.extensions import register_budget_primary_context_provider, register_scoped_cache_coverage
    from agentflow_core.plugins.budget_context import BudgetLineageRef
    from agentflow_core.plugins.contracts import ScopeRef
    from tests.fixtures.query_budget import measure_queries

    now = datetime(2026, 9, 20, 12, 30, tzinfo=timezone.utc)
    _freeze_usage_summary_clock(monkeypatch, now)
    product = BudgetLineageRef(provider="standalone", subject_type="product", subject_id="p")
    first = BudgetLineageRef(provider="standalone", subject_type="division", subject_id="a")
    second = BudgetLineageRef(provider="standalone", subject_type="division", subject_id="b")
    team = BudgetLineageRef(provider="standalone", subject_type="team", subject_id="a-team")
    sibling = BudgetLineageRef(provider="standalone", subject_type="product", subject_id="q")
    tenant = tenant_budget_context(TENANT)

    async def record(day, inputs, reads, *lineage, **kwargs):
        await _insert_event(
            created_at=day,
            input_tokens=inputs,
            cached_tokens=reads,
            budget_context=tenant.model_copy(update={"reporting_lineage": lineage}),
            **kwargs,
        )

    await record(now - timedelta(days=19), 900, 850, product, first)
    await record(now - timedelta(days=10), 100, 5, product, first)
    await record(
        now - timedelta(days=1),
        100,
        40,
        product,
        first,
        team,
        total_cost_usd=Decimal("0.00000000041"),
        provider="retired-provider",
        model_name="retired-model",
        agent_id=None,
        agent_name="RetiredAgent",
    )
    await record(now.replace(hour=11), 500, 35, product, second)
    await record(now, 200, 80, product, first, total_cost_usd=Decimal("0.00000000102"))
    await record(now, 900, 850, sibling)
    await record(now, 900, 850)
    await record(now, 900, 850, product, first, tenant=OTHER_TENANT)
    await record(now, 900, 850, product, first, metadata={"operation": "embedding"})
    await _prepare_closed_days()
    db = await get_database()
    async with db.async_session_factory() as session, session.begin():
        await refresh_usage_summary_hour(session, tenant=TENANT, now=now)

    async def report(subject, start, range_="7d", clock=now):
        with measure_queries(db.engine.sync_engine) as budget:
            result = await load_scoped_cache_report(
                tenant=TENANT,
                scope=ScopeRef(provider=subject.provider, scope_type=subject.subject_type, scope_id=subject.subject_id),
                range_=range_,
                covered_since=start.date(),
                now=clock,
            )
        assert len(budget.statements) == 1
        assert budget.checkouts == 1
        return result

    start = now - timedelta(days=16)
    parent = await report(product, start)
    division = await report(first, start)
    # Same loader arguments as the legacy extension route, against the same ledger and clock.
    headers = cache_directory.select(
        first.provider, (product.subject_type, product.subject_id), (first.subject_type, first.subject_id)
    )
    register_budget_primary_context_provider(cache_directory.context)
    register_scoped_cache_coverage(first.provider, recorded_since=start.date())
    async with authed_client as client:
        response = await client.get(_CACHE_URL, headers=headers)
    assert response.json() == division.model_dump(mode="json")
    assert (parent.totals.requests, parent.totals.input_tokens, parent.totals.cached_tokens) == (3, 800, 155)
    assert (division.totals.requests, division.totals.input_tokens, division.totals.cached_tokens) == (2, 300, 120)
    assert [day.input_tokens for day in division.by_day] == [0, 0, 0, 0, 0, 100, 200]
    assert {row.model: row.cost_usd_exact for row in division.by_model} == {
        "retired-model": "0.00000000041",
        "claude-opus-4-7": "0.00000000102",
    }
    assert division.comparison is not None
    assert division.comparison.cache_hit_rate_change_pp == pytest.approx(35)
    history = await report(first, start, "all")
    assert history.coverage_limited and history.since == start.date()
    assert history.totals.requests == 3 and history.comparison is None
    partial = await report(first, now - timedelta(days=2))
    assert partial.coverage_limited and partial.comparison is None
    assert len(partial.by_day) == 3
    leaf = await report(team, start, clock=now.astimezone(timezone(timedelta(hours=14))))
    assert (leaf.totals.requests, leaf.totals.input_tokens, leaf.totals.cached_tokens) == (1, 100, 40)
    with (
        measure_queries(db.engine.sync_engine) as budget,
        pytest.raises(ValueError, match="does not match the active tenant"),
    ):
        await load_scoped_cache_report(
            tenant=OTHER_TENANT,
            scope=ScopeRef(provider="standalone", scope_type="product", scope_id="p"),
            range_="7d",
            covered_since=start.date(),
            now=now,
        )
    assert budget.statements == [] and budget.checkouts == 0
    with measure_queries(db.engine.sync_engine) as budget, pytest.raises(ValueError, match="coverage has not started"):
        await report(first, now + timedelta(days=1))
    assert budget.statements == [] and budget.checkouts == 0
    # Late historical events dirty an already published bucket. Reads must refuse
    # incomplete coverage, never silently return stale totals or repair on GET.
    await record(now - timedelta(days=1), 10, 2, product, first)
    with measure_queries(db.engine.sync_engine) as budget, pytest.raises(ReportingCoverageUnavailable):
        await report(first, start)
    assert len(budget.statements) == 1 and budget.checkouts == 1


@pytest.mark.asyncio
async def test_scoped_daily_hourly_and_live_reporting_preserves_funder_and_attribution(
    app_dependency_overrides, authed_client, monkeypatch
):
    from agentflow_core.billing.scoped_usage_summary import load_scoped_usage_summary
    from agentflow_core.billing.usage_summary import refresh_usage_summary_day, refresh_usage_summary_hour
    from agentflow_core.budget.contributions import BudgetReportingEntitlement
    from agentflow_core.plugins.budget_context import BudgetContext, BudgetLineageRef, BudgetSubject

    now = datetime(2026, 9, 7, 12, 30, tzinfo=timezone.utc)
    _freeze_usage_summary_clock(monkeypatch, now)
    hq = BudgetSubject(provider="test-extension", subject_type="hq", subject_id="hq-1")
    account = BudgetSubject(provider="test-extension", subject_type="account", subject_id="a")
    sibling = BudgetSubject(provider="test-extension", subject_type="account", subject_id="b")
    pooled = BudgetContext(
        provider="test-extension",
        funder_subject=hq,
        attribution_subject=account,
        reporting_lineage=(BudgetLineageRef(**hq.model_dump()), BudgetLineageRef(**account.model_dump())),
    )
    independent = BudgetContext(
        provider="test-extension",
        funder_subject=sibling,
        attribution_subject=sibling,
        reporting_lineage=(BudgetLineageRef(**hq.model_dump()), BudgetLineageRef(**sibling.model_dump())),
    )
    for instant, amount in ((now - timedelta(days=1), "2"), (now.replace(hour=11), "3"), (now, "5")):
        await _insert_event(created_at=instant, total_cost_usd=Decimal(amount), budget_context=pooled)
        await _insert_event(created_at=instant, total_cost_usd=Decimal("7"), budget_context=independent)
        await _insert_event(created_at=instant, total_cost_usd=Decimal("11"))  # genuinely unattributed
    db = await get_database()
    async with db.async_session_factory() as session, session.begin():
        await refresh_usage_summary_day(session, tenant=TENANT, now=now)
    async with db.async_session_factory() as session, session.begin():
        await refresh_usage_summary_hour(session, tenant=TENANT, now=now)
    selected = BudgetReportingEntitlement.for_attribution_subjects((account,), required_lineage_subject=hq)
    async with db.async_session_factory() as session:
        rollups, lineage, funded = await load_scoped_usage_summary(
            session,
            tenant=TENANT,
            since=(now - timedelta(days=7)).date(),
            now=now + timedelta(microseconds=1),
            entitlement=selected,
            context=pooled,
        )
        assert next(r.total_cost_usd for r in rollups if r.rollup_schema == "total") == Decimal("10")
        assert funded == Decimal("10")  # independent sibling never consumes this HQ funder
        assert next(r.direct_cost_usd for r in lineage if r.subject_id == "a") == Decimal("10")
        assert next(r.descendant_cost_usd for r in lineage if r.subject_id == "hq-1") == Decimal("10")
        # A later mode switch changes the current funder, never old evidence.
        switched = pooled.model_copy(update={"funder_subject": account})
        _, _, switched_funded = await load_scoped_usage_summary(
            session,
            tenant=TENANT,
            since=(now - timedelta(days=7)).date(),
            now=now + timedelta(microseconds=1),
            entitlement=selected,
            context=switched,
        )
        assert switched_funded == 0

    async def entitlement_provider(**_kwargs):
        return selected

    import agentflow_core.app.endpoints.budget as budget_endpoints

    monkeypatch.setattr(budget_endpoints, "resolve_budget_reporting_entitlement", entitlement_provider)
    monkeypatch.setattr(budget_endpoints, "datetime", usage_endpoints.datetime)
    app_dependency_overrides[get_current_user] = lambda: authenticated_principal_fixture(
        user_id=canonical_test_user_id("auth0|tenant-admin"),
        email="admin@example.com",
        tenant_name=TENANT,
        token_scopes=["agentflow:admin"],
        runtime_budget_context=pooled,
    )
    async with authed_client as client:
        response = await client.get("/api/v1/admin/usage/summary?range=7d")
        assert response.status_code == 200, response.text
        assert Decimal(response.json()["totals"]["cost_usd_exact"]) == Decimal("10")
        assert response.json()["totals"]["requests"] == 3
        budget_response = await client.get("/api/v1/admin/budget/usage?days=7")
        assert budget_response.status_code == 200, budget_response.text
        budget_body = budget_response.json()
        assert budget_body["primary_budget"]["recorded_monthly_cost_usd_exact"] == "10"
        assert next(r["cost_usd_exact"] for r in budget_body["rollups"] if r["rollup_schema"] == "total") == "10"


@pytest.mark.asyncio
async def test_hourly_worker_lag_race_and_rolling_version_fail_closed(authed_client, monkeypatch):
    from agentflow_core.billing.usage_summary import refresh_usage_summary_day, refresh_usage_summary_hour

    now = datetime(2026, 9, 7, 12, 30, tzinfo=timezone.utc)
    _freeze_usage_summary_clock(monkeypatch, now)
    await _insert_event(created_at=now.replace(hour=9), total_cost_usd=Decimal("1"))
    db = await get_database()
    async with authed_client as client:
        assert (await client.get("/api/v1/admin/usage/summary")).status_code == 503
        async with db.async_session_factory() as session:
            await refresh_usage_summary_hour(session, tenant=TENANT, now=now)
            await session.rollback()
        assert (await client.get("/api/v1/admin/usage/summary")).status_code == 503
        async with db.async_session_factory() as session, session.begin():
            await refresh_usage_summary_hour(session, tenant=TENANT, now=now)
            await _insert_event(created_at=now.replace(hour=9), total_cost_usd=Decimal("0.5"))
        # New marker survives the worker snapshot and cannot disappear on commit.
        assert (await client.get("/api/v1/admin/usage/summary")).status_code == 503
        for _ in range(4):
            async with db.async_session_factory() as session, session.begin():
                await refresh_usage_summary_hour(session, tenant=TENANT, now=now)
        assert (await client.get("/api/v1/admin/usage/summary")).status_code == 200
        tomorrow = now + timedelta(days=1)
        _freeze_usage_summary_clock(monkeypatch, tomorrow)
        async with db.async_session_factory() as session, session.begin():
            await refresh_usage_summary_day(session, tenant=TENANT, now=tomorrow)
        async with db.async_session_factory() as session, session.begin():
            assert await session.scalar(sa.text("SELECT count(*) FROM usage_summary_hourly")) == 0
            # A still-running old worker may publish old-grain buckets during a rollout.
            await session.execute(sa.text("UPDATE usage_summary_daily SET projection_version = 1"))
        assert (await client.get("/api/v1/admin/usage/summary")).status_code == 503
        async with db.async_session_factory() as session, session.begin():
            await refresh_usage_summary_day(session, tenant=TENANT, now=tomorrow)
        result = await client.get("/api/v1/admin/usage/summary")
        assert result.status_code == 200, result.text
        assert result.json()["totals"]["cost_usd_exact"] == "1.5"


@pytest.mark.asyncio
async def test_hourly_rollup_boundary_retry_and_late_adjustment(authed_client, monkeypatch):
    from agentflow_core.billing.usage_summary import refresh_usage_summary_hour

    now = datetime(2026, 9, 7, 12, 30, tzinfo=timezone.utc)
    _freeze_usage_summary_clock(monkeypatch, now)
    event_id = await _insert_event(created_at=now.replace(hour=11, minute=59), total_cost_usd=Decimal("2"))
    await _insert_event(created_at=now.replace(minute=0), total_cost_usd=Decimal("0.125"))
    db = await get_database()
    for _ in range(2):
        async with db.async_session_factory() as session, session.begin():
            await refresh_usage_summary_hour(session, tenant=TENANT, now=now)
    async with authed_client as client:
        response = await client.get("/api/v1/admin/usage/summary?range=7d")
        assert response.status_code == 200, response.text
        assert Decimal(response.json()["totals"]["cost_usd_exact"]) == Decimal("2.125")
        assert response.json()["totals"]["requests"] == 2
        await _insert_adjustment(usage_event_id=event_id, amount_usd=Decimal("-0.25"))
        assert (await client.get("/api/v1/admin/usage/summary?range=7d")).status_code == 503
        async with db.async_session_factory() as session, session.begin():
            await refresh_usage_summary_hour(session, tenant=TENANT, now=now)
        repaired = await client.get("/api/v1/admin/usage/summary?range=7d")
        assert repaired.status_code == 200, repaired.text
        assert Decimal(repaired.json()["totals"]["cost_usd_exact"]) == Decimal("1.875")


@pytest.mark.asyncio
async def test_closed_day_rollup_matches_live_and_refreshes_late_usage(authed_client):
    from agentflow_core.billing.usage_summary import refresh_usage_summary_day

    yesterday = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=1)
    await _insert_event(created_at=yesterday, total_cost_usd=Decimal("1.25"))
    await _insert_event(total_cost_usd=Decimal("0.125"))
    db = await get_database()
    async with db.async_session_factory() as session, session.begin():
        await refresh_usage_summary_day(session, tenant=TENANT, day=yesterday.date())
    async with authed_client as client:
        first = await client.get("/api/v1/admin/usage/summary?range=7d")
        assert first.status_code == 200, first.text
        assert Decimal(first.json()["totals"]["cost_usd_exact"]) == Decimal("1.375")
        await _insert_event(created_at=yesterday, total_cost_usd=Decimal("0.375"))
        async with db.async_session_factory() as session, session.begin():
            await refresh_usage_summary_day(session, tenant=TENANT, day=yesterday.date())
        second = await client.get("/api/v1/admin/usage/summary?range=7d")
        assert second.status_code == 200, second.text
        assert Decimal(second.json()["totals"]["cost_usd_exact"]) == Decimal("1.750")
        assert second.json()["totals"]["requests"] == 3


@pytest.mark.asyncio
async def test_daily_rollup_retries_and_racing_commit_preserve_exact_coverage(authed_client):
    from agentflow_core.billing.usage_summary import refresh_usage_summary_day

    yesterday = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=1)
    event_id = await _insert_event(created_at=yesterday, total_cost_usd=Decimal("2"))
    db = await get_database()
    async with authed_client as client:
        missing = await client.get("/api/v1/admin/usage/summary?range=7d")
        assert missing.status_code == 503
        assert missing.headers["retry-after"] == "30"
        # A rollback publishes neither buckets nor coverage.
        async with db.async_session_factory() as session:
            await refresh_usage_summary_day(session, tenant=TENANT)
            await session.rollback()
        assert (await client.get("/api/v1/admin/usage/summary?range=7d")).status_code == 503
        # Commit a source write after the worker snapshot, before its commit.
        async with db.async_session_factory() as session, session.begin():
            await refresh_usage_summary_day(session, tenant=TENANT)
            await _insert_event(created_at=yesterday, total_cost_usd=Decimal("0.5"))
        assert (await client.get("/api/v1/admin/usage/summary?range=7d")).status_code == 503
        await _prepare_closed_days()
        await _insert_adjustment(usage_event_id=event_id, amount_usd=Decimal("-0.25"))
        assert (await client.get("/api/v1/admin/usage/summary?range=7d")).status_code == 503
        # Two complete replacements are idempotent, including corrections.
        for _ in range(2):
            async with db.async_session_factory() as session, session.begin():
                await refresh_usage_summary_day(session, tenant=TENANT, day=yesterday.date())
        final = await client.get("/api/v1/admin/usage/summary?range=7d")
        assert final.status_code == 200, final.text
        assert Decimal(final.json()["totals"]["cost_usd_exact"]) == Decimal("2.25")
        assert final.json()["totals"]["requests"] == 2


@pytest.mark.asyncio
async def test_daily_rollup_utc_month_cutover_and_duplicate_worker(authed_client, monkeypatch):
    from agentflow_core.billing.usage_summary import refresh_usage_summary_day

    midnight = datetime(2026, 9, 1, tzinfo=timezone.utc)
    previous = midnight - timedelta(microseconds=1)
    await _insert_event(created_at=previous, total_cost_usd=Decimal("2.25"))
    await _insert_event(created_at=midnight, total_cost_usd=Decimal("0.125"))
    db = await get_database()
    # A still-open day is never materialized, even if a future event exists.
    async with db.async_session_factory() as session, session.begin():
        assert await refresh_usage_summary_day(session, tenant=TENANT, now=previous) is None
    _freeze_usage_summary_clock(monkeypatch, midnight)
    async with authed_client as client:
        assert (await client.get("/api/v1/admin/usage/summary?range=7d")).status_code == 503
        async with db.async_session_factory() as first, first.begin():
            assert await refresh_usage_summary_day(first, tenant=TENANT, now=midnight) == previous.date()
            async with db.async_session_factory() as duplicate, duplicate.begin():
                assert await refresh_usage_summary_day(duplicate, tenant=TENANT, now=midnight) is None
        response = await client.get("/api/v1/admin/usage/summary?range=7d")
        assert response.status_code == 200, response.text
        body = response.json()
        assert Decimal(body["totals"]["cost_usd_exact"]) == Decimal("2.375")
        assert body["totals"]["requests"] == 2
        assert Decimal(body["budget"]["recorded_monthly_cost_usd_exact"]) == Decimal("0.125")


@pytest.mark.asyncio
async def test_reporting_deadline_cancels_postgres_and_leaves_pool_usable(authed_client, monkeypatch):
    db = await get_database()
    monkeypatch.setattr(usage_endpoints, "REPORTING_DEADLINE_SECONDS", 0.2)
    backend_pid = None

    @usage_endpoints._bounded_reporting_read
    async def slow_read():
        nonlocal backend_pid
        async with db.async_session_factory() as session:
            backend_pid = await session.scalar(sa.text("SELECT pg_backend_pid()"))
            await session.execute(sa.text("SELECT pg_sleep(10)"))

    with pytest.raises(HTTPException) as failure:
        await slow_read()
    assert failure.value.status_code == 504
    assert backend_pid is not None
    async with db.async_session_factory() as session:
        assert await session.scalar(sa.text("SELECT 1")) == 1
        assert (
            await session.scalar(
                sa.text("SELECT count(*) FROM pg_stat_activity WHERE pid = :pid AND state = 'active'"),
                {"pid": backend_pid},
            )
            == 0
        )


@pytest.fixture
async def restored_legacy_reporting_tenant(monkeypatch, database_at):
    """Restore a pre-contract receipt on the previous release and adopt it through the actual cutover."""
    with database_at("0387_approval_dispatch_wait") as (config, engine):
        tenant = engine.url.database
        try:
            monkeypatch.setattr(sys.modules[__name__], "TENANT", tenant)
            monkeypatch.setenv("TENANT", tenant)
            async with tenant_context(tenant):
                event_id = await _insert_event(
                    tenant=tenant,
                    user_id=canonical_test_user_id("auth0|alice"),
                    provider="legacy",
                    model_name="legacy-embedding",
                    input_tokens=30,
                    output_tokens=7,
                    total_cost_usd=Decimal("99.99"),
                    accounting_contract_version=None,
                    metadata={"operation": "embedding", "provider_usage": {"cost": "99.99"}},
                )
                await asyncio.to_thread(command.upgrade, config, "head")
                yield event_id
        finally:
            from tests.integration.conftest import _drop_tenant_database

            await _drop_tenant_database(TenantProvisioner(), tenant)


@pytest.mark.asyncio
async def test_customer_spend_ignores_legacy_money_but_preserves_operational_usage(
    authed_client, restored_legacy_reporting_tenant
):
    db = await get_database()
    for mutation in (
        "UPDATE llm_usage_events SET input_tokens = 321 WHERE id=:id",
        "DELETE FROM llm_usage_events WHERE id=:id",
    ):
        with pytest.raises(sa.exc.DBAPIError):
            async with db.async_session_factory() as session, session.begin():
                await session.execute(sa.text(mutation), {"id": uuid.UUID(restored_legacy_reporting_tenant)})
    user_id = canonical_test_user_id("auth0|alice")
    await _insert_event(
        user_id=user_id,
        provider="openai",
        model_name="gpt-exact",
        input_tokens=10,
        output_tokens=5,
        total_cost_usd=Decimal("1.25"),
    )
    await _insert_pending_usage_outbox(
        user_id=user_id,
        total_cost_usd=Decimal("77.77"),
        accounting_contract_version=0,
    )

    async with authed_client as client:
        summary_response = await client.get("/api/v1/admin/usage/summary?range=7d")
        user_response = await client.get(
            "/api/v1/admin/usage/user-breakdown",
            params={"range": "7d", "user_id": user_id},
        )
        events_response = await client.get("/api/v1/admin/usage/events?range=7d&limit=10")
        csv_response = await client.get("/api/v1/admin/usage/events.csv?range=7d")
        metrics_response = await client.get("/api/v1/admin/usage/metrics?range=7d")

    assert summary_response.status_code == 200, summary_response.text
    summary = _json_with_exact_money(summary_response)
    assert summary["totals"]["cost_usd"] == Decimal("1.25")
    assert summary["totals"]["requests"] == 2
    assert summary["totals"]["input_tokens"] == 40
    assert summary["totals"]["output_tokens"] == 12
    assert summary["totals"]["embedding_requests"] == 1
    assert summary["totals"]["embedding_cost_usd"] == Decimal("0")
    assert summary["budget"]["recorded_monthly_cost_usd"] == Decimal("1.25")
    assert summary["by_user"][0]["cost_usd"] == Decimal("1.25")
    assert summary["by_user"][0]["recorded_monthly_cost_usd"] == Decimal("1.25")
    by_model = {row["model"]: row for row in summary["by_model"]}
    assert by_model["gpt-exact"]["cost_usd"] == Decimal("1.25")
    assert by_model["legacy-embedding"]["cost_usd"] == Decimal("0")
    assert by_model["legacy-embedding"]["requests"] == 1

    assert user_response.status_code == 200, user_response.text
    user = _json_with_exact_money(user_response)
    assert user["totals"]["cost_usd"] == Decimal("1.25")
    assert user["totals"]["requests"] == 2
    assert user["totals"]["input_tokens"] == 40

    assert events_response.status_code == 200, events_response.text
    legacy_event = next(
        event
        for event in _json_with_exact_money(events_response)["events"]
        if event["model_name"] == "legacy-embedding"
    )
    assert legacy_event["input_cost_usd"] is None
    assert legacy_event["output_cost_usd"] is None
    assert legacy_event["total_cost_usd"] is None
    assert legacy_event["input_tokens"] == 30
    assert csv_response.status_code == 200
    assert legacy_event["total_cost_usd_exact"] is None
    assert legacy_event["adjustments_usd"] is None
    assert legacy_event["adjustments_usd_exact"] is None
    assert legacy_event["input_cost_usd"] is None
    assert legacy_event["pricing_version"] is None
    assert legacy_event["pricing_basis"] == {}
    assert legacy_event["metadata"] == {"operation": "embedding"}

    csv_legacy = next(
        row for row in csv.DictReader(io.StringIO(csv_response.text)) if row["model_name"] == "legacy-embedding"
    )
    assert csv_legacy["total_cost_usd"] == ""
    assert csv_legacy["adjustments_usd"] == ""
    assert csv_legacy["pricing_version"] == ""
    assert json.loads(csv_legacy["pricing_basis"]) == {}
    assert json.loads(csv_legacy["metadata"]) == {"operation": "embedding"}

    assert metrics_response.status_code == 200, metrics_response.text
    metrics = _json_with_exact_money(metrics_response)
    assert metrics["totals"]["requests"] == 2
    assert metrics["totals"]["embedding_requests"] == 1
    assert metrics["totals"]["embedding_cost_usd"] == Decimal("0")


def _freeze_usage_summary_clock(monkeypatch: pytest.MonkeyPatch, frozen_now: datetime) -> datetime:
    import agentflow_core.app.endpoints.usage as usage_endpoint

    class FixedDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            if tz is None:
                return frozen_now.replace(tzinfo=None)
            return frozen_now.astimezone(tz)

    monkeypatch.setattr(usage_endpoint, "datetime", FixedDateTime)
    return frozen_now


@pytest.fixture(autouse=True)
def _reporting_tenant(processing_tenant, monkeypatch):
    monkeypatch.setattr(sys.modules[__name__], "TENANT", processing_tenant)


@pytest.fixture
def known_price_model(monkeypatch):
    """Install a deterministic test-only price sheet for summary math tests."""
    install_known_price_model(monkeypatch)
    yield KNOWN_PRICE_MODEL


async def test_usage_summary_rejects_non_admin_users(non_admin_client):
    async with non_admin_client as client:
        resp = await client.get("/api/v1/admin/usage/summary")

    assert resp.status_code == 403, resp.text


async def _prepare_closed_days():
    from agentflow_core.billing.usage_summary import refresh_usage_summary_day

    db = await get_database()
    for _ in range(366):
        async with db.async_session_factory() as session, session.begin():
            day = await refresh_usage_summary_day(
                session, tenant=TENANT, now=usage_endpoints.datetime.now(timezone.utc)
            )
        if day is None:
            return
    raise AssertionError("Fixture backfill did not converge")


async def _insert_event(
    *,
    tenant: str | None = None,
    user_id: str | None = canonical_test_user_id("auth0|alice"),
    principal_type: str = "human",
    agent_id: str | None = "agent_a",
    agent_name: str | None = "MainAgent",
    provider: str = "anthropic",
    model_name: str = "claude-opus-4-7",
    input_tokens: int = 100,
    output_tokens: int = 200,
    cached_tokens: int = 0,
    cache_write_tokens: int = 0,
    reasoning_tokens: int = 0,
    total_cost_usd: Decimal | int | float = Decimal("0.5"),
    input_cost_usd: Decimal | int | float | None = None,
    output_cost_usd: Decimal | int | float | None = None,
    success: bool = True,
    created_at: datetime | None = None,
    conversation_id: str | None = None,
    metadata: dict[str, object] | None = None,
    accounting_contract_version: int | None = 1,
    budget_context=None,
) -> str:
    """Insert a single row into ``llm_usage_events`` with sensible defaults.

    Uses an explicit ``created_at`` when provided so range-filter tests
    can backdate rows. Writes through the current tenant DB session so
    the insert lands in the same database the endpoint will query.
    """
    tenant = TENANT if tenant is None else tenant
    exact_total = Decimal(str(total_cost_usd))
    exact_input = exact_total if input_cost_usd is None else Decimal(str(input_cost_usd))
    exact_output = Decimal("0") if output_cost_usd is None else Decimal(str(output_cost_usd))
    if exact_input + exact_output != exact_total:
        raise ValueError("rate-card fixture component costs must sum to total_cost_usd")

    db = await get_database()
    sql = sa.text(
        """
        INSERT INTO llm_usage_events (
            usage_event_key, created_at, tenant_name, user_id, principal_type,
            agent_id, agent_name, conversation_id, provider, model_name,
            input_tokens, output_tokens, cached_tokens, cache_write_tokens, reasoning_tokens,
            input_cost_usd, output_cost_usd, total_cost_usd,
            pricing_version, success, metadata,
            budget_reporting_lineage,
            """
        + CANONICAL_USAGE_COLUMNS_SQL
        + """
        ) VALUES (
            :usage_event_key, COALESCE(:created_at, NOW()), :tenant_name, :user_id, :principal_type,
            :agent_id, :agent_name, :conversation_id, :provider, :model_name,
            :input_tokens, :output_tokens, :cached_tokens, :cache_write_tokens, :reasoning_tokens,
            :input_cost_usd, :output_cost_usd, :total_cost_usd,
            :pricing_version, :success, CAST(:metadata AS JSONB),
            CAST(:budget_reporting_lineage AS JSONB),
            """
        + CANONICAL_USAGE_VALUES_SQL
        + """
        )
        RETURNING id
        """
    )
    charge_params = canonical_usage_params(
        tenant_name=tenant,
        created_at=created_at,
        total_cost_usd=exact_total,
    )
    constraint_definition: str | None = None
    from agentflow_core.budget.identity import canonical_budget_subject_key, canonical_budget_subject_key_for

    attribution = budget_context.attribution_subject if budget_context is not None else None
    scope_params = {
        "budget_subject_key": canonical_budget_subject_key(budget_context) if budget_context is not None else None,
        "attribution_subject_key": canonical_budget_subject_key_for(
            attribution, context_provider=budget_context.provider
        )
        if attribution is not None
        else None,
        "attribution_provider": attribution.provider if attribution is not None else None,
        "attribution_subject_type": attribution.subject_type if attribution is not None else None,
        "attribution_subject_id": attribution.subject_id if attribution is not None else None,
        "budget_reporting_lineage": json.dumps([s.model_dump(by_alias=True) for s in budget_context.reporting_lineage])
        if budget_context is not None
        else None,
    }
    if budget_context is None:
        scope_params = {"budget_reporting_lineage": None}
    else:
        scope_params.update(
            {
                "budget_provider": budget_context.provider,
                "budget_subject_type": budget_context.funder_subject.subject_type,
                "budget_subject_id": budget_context.funder_subject.subject_id,
            }
        )
    if accounting_contract_version != 1:
        charge_params.update(
            {
                "accounting_contract_version": accounting_contract_version,
                "usage_event_digest": None,
                "billable_line_items": None,
                "charge_source": None,
                "charge_currency": None,
                "charge_digest": None,
                "charge_source_reference": None,
                "installation_id": None,
                "billing_scope_id": None,
                "credential_version_id": None,
                "rate_card_id": None,
            }
        )

    async with db.async_session_factory() as session:
        if accounting_contract_version != 1:
            constraint_definition = await session.scalar(
                sa.text(
                    """
                    SELECT pg_get_constraintdef(oid)
                    FROM pg_constraint
                    WHERE conrelid = 'llm_usage_events'::regclass
                      AND conname = :constraint_name
                    """
                ),
                {"constraint_name": _EXECUTION_CHARGE_CONSTRAINT},
            )
            assert constraint_definition is not None
            await session.execute(
                sa.text(f"ALTER TABLE llm_usage_events DROP CONSTRAINT {_EXECUTION_CHARGE_CONSTRAINT}")
            )
        event_key = f"report-{uuid.uuid4().hex}"
        if accounting_contract_version == 1:
            await seed_settled_reporting_attempt(
                session,
                key=event_key,
                digest=charge_params["usage_event_digest"],
                tenant=tenant,
                subject=scope_params.get("budget_subject_key", charge_params["budget_subject_key"]),
                period=charge_params["budget_period_start"],
                provider=provider,
                model=model_name,
                total=exact_total,
            )
        event_id = await session.scalar(
            sql,
            {
                "usage_event_key": event_key,
                "created_at": created_at,
                "tenant_name": tenant,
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
                "reasoning_tokens": reasoning_tokens,
                "input_cost_usd": exact_input,
                "output_cost_usd": exact_output,
                "total_cost_usd": exact_total,
                "pricing_version": "2026-04-23",
                "success": success,
                "metadata": json.dumps(metadata or {}),
                **charge_params,
                **scope_params,
            },
        )
        if constraint_definition is not None:
            await session.execute(
                sa.text(
                    f"ALTER TABLE llm_usage_events ADD CONSTRAINT "
                    f"{_EXECUTION_CHARGE_CONSTRAINT} {constraint_definition}"
                )
            )
        await session.commit()
    assert event_id is not None
    return str(event_id)


async def _insert_adjustment(*, usage_event_id: str, amount_usd: Decimal) -> None:
    adjustment = LlmUsageAdjustment(
        adjustment_key=f"usage-summary-adjustment-{uuid.uuid4()}",
        usage_event_id=usage_event_id,
        amount_usd=amount_usd,
        actor_id="usage-summary-test",
        reason="Verify effective usage-event totals",
        created_at=datetime.now(timezone.utc),
    )
    db = await get_database()
    async with db.async_session_factory() as session:
        assert await insert_llm_usage_adjustment_in_session(session, adjustment) is True
        await session.commit()


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", ["openai", "anthropic", "bedrock"])
async def test_daily_reconciliation_reports_adjusted_provider_drift(provider, monkeypatch, tmp_path):
    from agentflow_core.bootstrap.tenant_bootstrap import _seed_scheduled_jobs
    from agentflow_core.workers import provider_cost_reconciliation as billing_job
    from agentflow_core.workers.scheduled_job_catalog import get_scheduled_job_specs
    from agentflow_core.workers.scheduled_job_handlers import register_all_handlers
    from agentflow_core.workers.scheduled_job_worker import ScheduledJobLane, poll_tenant

    yesterday = datetime.now(timezone.utc) - timedelta(days=1)
    event_id = await _insert_event(provider=provider, total_cost_usd=2, created_at=yesterday)
    await _insert_adjustment(usage_event_id=event_id, amount_usd=Decimal("-0.5"))
    await _insert_event(provider="openrouter", created_at=yesterday)
    await _insert_event(provider=provider, created_at=yesterday - timedelta(days=1))

    def cost_response(request):
        query = request.url.params
        if provider == "anthropic":
            assert request.headers["x-api-key"] == "test-admin" and "authorization" not in request.headers
            assert query["workspace_ids[]"] == "dedicated" and query["group_by[]"] == "workspace_id"
            return Response(
                200,
                json={
                    "data_refreshed_at": query["ending_at"],
                    "has_more": False,
                    "data": [
                        {
                            "starting_at": query["starting_at"],
                            "ending_at": query["ending_at"],
                            "group": {"workspace_id": "dedicated"},
                            "cost": {"currency": "USD", "amount": "151.000000"},
                        }
                    ],
                },
            )
        assert request.headers["authorization"] == "Bearer test-admin" and "x-api-key" not in request.headers
        assert query["project_ids[]"] == "dedicated" and query["group_by[]"] == "project_id"
        return Response(
            200,
            json={
                "has_more": False,
                "data": [
                    {
                        "start_time": int(query["start_time"]),
                        "end_time": int(query["end_time"]),
                        "results": [{"project_id": "dedicated", "amount": {"value": 1.51, "currency": "usd"}}],
                    }
                ],
            },
        )

    if provider == "bedrock":
        import boto3
        from botocore.stub import Stubber

        ce = boto3.client("ce", region_name="us-east-1", aws_access_key_id="test", aws_secret_access_key="test")
        stub = Stubber(ce)
        period = {"Start": yesterday.date().isoformat(), "End": (yesterday.date() + timedelta(days=1)).isoformat()}
        tag = "agentflow-billing-scope"
        stub.add_response(
            "get_cost_and_usage",
            {
                "ResultsByTime": [
                    {
                        "TimePeriod": period,
                        "Estimated": False,
                        "Groups": [
                            {
                                "Keys": [f"{tag}$dedicated"],
                                "Metrics": {"UnblendedCost": {"Amount": "1.51", "Unit": "USD"}},
                            }
                        ],
                    }
                ],
            },
            {
                "TimePeriod": period,
                "Granularity": "DAILY",
                "Metrics": ["UnblendedCost"],
                "Filter": {"Tags": {"Key": tag, "Values": ["dedicated"], "MatchOptions": ["EQUALS"]}},
                "GroupBy": [{"Type": "TAG", "Key": tag}],
            },
        )
        stub.activate()

        def cost_client(service, *, region_name):
            assert (service, region_name) == ("ce", "us-east-1")
            return ce

        monkeypatch.setattr("agentflow_core.billing.provider_reconciliation.create_aws_client", cost_client)

    scope = {
        "tenant": TENANT,
        "provider": provider,
        "billing_scope_id": f"test-scope:{TENANT}",
        "provider_scope": "dedicated",
        "alert_threshold_percent": "0.7" if provider == "openai" else "0.6",
    }
    mapping = tmp_path / "installation.json"
    mapping.write_text(json.dumps([scope]))
    configure_process_settings(monkeypatch, AGENTFLOW_BILLING_RECONCILIATION_SCOPES_FILE=str(mapping))
    monkeypatch.setenv("OPENAI_ADMIN_KEY", "test-admin")
    monkeypatch.setenv("ANTHROPIC_ADMIN_KEY", "test-admin")
    monkeypatch.setattr(
        billing_job, "create_http_client", lambda **kw: AsyncClient(transport=MockTransport(cost_response), **kw)
    )
    assert all(spec["job_type"] != billing_job.JOB_TYPE for spec in get_scheduled_job_specs("unmapped"))
    register_all_handlers()
    async with tenant_context(TENANT):
        db = await get_database()
        await _seed_scheduled_jobs(db, TENANT)
        async with db.async_session_factory() as session, session.begin():
            await session.execute(
                sa.text("UPDATE scheduled_jobs SET next_run_at=now() WHERE job_type=:job"),
                {"job": billing_job.JOB_TYPE},
            )
        await poll_tenant(TENANT, lane=ScheduledJobLane.REPORTING)
        async with db.async_session_factory() as session:
            saved = (
                await session.execute(
                    sa.text(
                        "SELECT e.status, e.error, e.result_json FROM scheduled_job_executions e "
                        "JOIN scheduled_jobs j ON j.id = e.job_id WHERE j.job_type = :job"
                    ),
                    {"job": billing_job.JOB_TYPE},
                )
            ).one()
    assert saved.status == "completed", saved.error
    (result,) = saved.result_json["reports"]
    assert result["alert"] is (provider != "openai")
    assert result["status"] == "drift" and result["ledger_events"] == 1
    assert Decimal(result["ledger_minus_provider_usd"]) == Decimal("-0.01")


@pytest.mark.asyncio
async def test_usage_summary_aggregates_effective_adjusted_cost(authed_client) -> None:
    event_id = await _insert_event(
        agent_id="adjusted-agent",
        agent_name="AdjustedAgent",
        total_cost_usd=2,
    )
    await _insert_adjustment(usage_event_id=event_id, amount_usd=Decimal("-0.5"))

    async with authed_client as client:
        response = await client.get("/api/v1/admin/usage/summary?range=7d")

    assert response.status_code == 200, response.text
    body = _json_with_exact_money(response)
    assert body["totals"]["cost_usd"] == Decimal("1.5")
    assert body["by_model"][0]["cost_usd"] == Decimal("1.5")
    assert body["by_agent"][0]["cost_usd"] == Decimal("1.5")


async def _record_known_priced_query(
    *,
    query_id: str,
    model_name: str,
    user_id: str,
    agent_id: str,
    agent_name: str,
    input_tokens: int,
    output_tokens: int,
    created_at: datetime,
) -> dict[str, object]:
    breakdown = compute_cost(model_name=model_name, input_tokens=input_tokens, output_tokens=output_tokens)
    payload = {
        "usage_event_key": f"usage_known_price_{query_id}",
        "created_at": created_at.isoformat(),
        "tenant_name": TENANT,
        "user_id": canonical_test_user_id(user_id),
        "principal_type": "human",
        "agent_id": agent_id,
        "agent_name": agent_name,
        "provider": "openai",
        "model_name": model_name,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "cached_tokens": 0,
        "cache_write_tokens": 0,
        "reasoning_tokens": 0,
        "input_cost_usd": breakdown["input_cost_usd"],
        "output_cost_usd": breakdown["output_cost_usd"],
        "cached_cost_usd": breakdown["cached_cost_usd"],
        "cache_write_cost_usd": breakdown["cache_write_cost_usd"],
        "total_cost_usd": breakdown["total_cost_usd"],
        "pricing_version": breakdown["pricing_version"],
        "pricing_basis": breakdown["pricing_basis"],
        "success": True,
        "metadata": {"query_id": query_id},
        # A usage row without a budget subject is rejected once the canonical
        # schema is active, which a migrated database is from the start.
        **canonical_usage_payload_fields(
            tenant_name=TENANT,
            created_at=created_at,
            total_cost_usd=breakdown["total_cost_usd"],
        ),
    }
    from agentflow_core.usage_contracts.llm_usage_outbox import LlmUsageOutboxPayload

    event = LlmUsageOutboxPayload.decode(payload)
    db = await get_database()
    async with db.async_session_factory() as session, session.begin():
        await seed_settled_reporting_attempt(
            session,
            key=event.usage_event_key,
            digest=event.usage_event_digest,
            tenant=TENANT,
            subject=payload["budget_subject_key"],
            period=created_at.date().replace(day=1),
            provider="openai",
            model=model_name,
            total=Decimal(str(breakdown["total_cost_usd"])),
        )
        await _record_llm_usage(payload, session=session)
    return breakdown


async def _insert_agent_conversation(
    *,
    agent_id: str,
    agent_name: str,
    conversation_id: str,
    user_id: str | None = canonical_test_user_id("auth0|alice"),
) -> None:
    db = await get_database()
    agent_sql = sa.text(
        """
        INSERT INTO agents (id, name, is_system_agent, archived_at)
        VALUES (:agent_id, :agent_name, false, NULL)
        ON CONFLICT (id) DO UPDATE SET name = EXCLUDED.name
        """
    )
    conversation_sql = sa.text(
        """
        INSERT INTO conversations (id, owner_user_id, title, agent_id, origin_type)
        VALUES (:conversation_id, :user_id, 'Usage summary test', :agent_id, 'user_chat')
        """
    )
    async with db.async_session_factory() as session:
        await session.execute(agent_sql, {"agent_id": agent_id, "agent_name": agent_name})
        await session.execute(
            conversation_sql,
            {"conversation_id": conversation_id, "user_id": user_id, "agent_id": agent_id},
        )
        await session.commit()


async def _insert_execution_metric(
    *,
    user_id: str | None = canonical_test_user_id("auth0|alice"),
    principal_type: str | None = None,
    agent_id: str = "usage_agent_main",
    agent_name: str = "Usage Test MainAgent",
    model_name: str = "claude-opus-4-7",
    input_tokens: int = 100,
    output_tokens: int = 200,
    total_cost_usd: float = 0.5,
    success: bool = True,
    timestamp: datetime | None = None,
    orphaned: bool = False,
) -> None:
    """Insert an ``execution_metrics`` row that must not count as recorded spend."""
    db = await get_database()
    created_at = (timestamp or datetime.now(timezone.utc)).astimezone(timezone.utc).replace(tzinfo=None)
    conversation_id = None if orphaned else f"usage_conv_{uuid.uuid4().hex[:12]}"
    if conversation_id is not None:
        await _insert_agent_conversation(
            agent_id=agent_id,
            agent_name=agent_name,
            conversation_id=conversation_id,
            user_id=user_id,
        )
    metric_sql = sa.text(
        """
        INSERT INTO execution_metrics (
            id, call_id, conversation_id, execution_type,
            total_tokens, input_tokens, output_tokens, total_cost, llm_calls,
            models_used, success, custom_metrics, timestamp
        ) VALUES (
            :metric_id, :call_id, :conversation_id, 'agent',
            :total_tokens, :input_tokens, :output_tokens, :total_cost, 1,
            CAST(:models_used AS JSON), :success, CAST(:custom_metrics AS JSON), :timestamp
        )
        """
    )
    custom_metrics = {"primary_model": model_name}
    if principal_type is not None:
        custom_metrics["principal_type"] = principal_type

    values = {
        "agent_id": agent_id,
        "agent_name": agent_name,
        "conversation_id": conversation_id,
        "user_id": user_id,
        "metric_id": f"usage_metric_{uuid.uuid4().hex[:12]}",
        "call_id": f"usage_call_{uuid.uuid4().hex[:12]}",
        "total_tokens": input_tokens + output_tokens,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "total_cost": total_cost_usd,
        "models_used": json.dumps([model_name]),
        "custom_metrics": json.dumps(custom_metrics),
        "success": success,
        "timestamp": created_at,
    }
    async with db.async_session_factory() as session:
        await session.execute(metric_sql, values)
        await session.commit()


async def _insert_pending_usage_outbox(
    *,
    user_id: str | None = "auth0|alice",
    total_cost_usd: Decimal | int | float = Decimal("0.75"),
    usage_event_key: str | None = None,
    accounting_contract_version: int = 1,
) -> None:
    db = await get_database()
    exact_total_cost_usd = Decimal(str(total_cost_usd))
    payload = {
        "usage_event_key": usage_event_key or f"usage_pending_{uuid.uuid4().hex[:12]}",
        "created_at": datetime.now(timezone.utc).isoformat(),
        "tenant_name": TENANT,
        "user_id": user_id,
        "principal_type": "human",
        "agent_id": "agent_a",
        "agent_name": "MainAgent",
        "provider": "anthropic",
        "model_name": "claude-opus-4-7",
        "input_tokens": 100,
        "output_tokens": 200,
        "cached_tokens": 0,
        "cache_write_tokens": 0,
        "reasoning_tokens": 0,
        "input_cost_usd": "0.1",
        "output_cost_usd": str(exact_total_cost_usd - Decimal("0.1")),
        "total_cost_usd": str(exact_total_cost_usd),
        "pricing_version": "2026-04-23",
        "pricing_basis": {},
        "success": True,
        "metadata": {},
        "accounting_contract_version": accounting_contract_version,
    }
    async with db.async_session_factory() as session:
        await session.execute(
            sa.text(
                """
                WITH outbox AS (
                    INSERT INTO persistence_outbox (handler, payload)
                    VALUES (:handler, CAST(:payload AS JSONB))
                    RETURNING id
                )
                INSERT INTO persistence_outbox_llm_usage (
                    outbox_id,
                    usage_event_key,
                    usage_tenant_name,
                    usage_user_id,
                    usage_principal_type,
                    usage_created_at,
                    usage_total_cost_usd,
                    usage_budget_subject_key,
                    usage_attribution_subject_key,
                    usage_budget_period_start
                )
                SELECT
                    id,
                    :usage_event_key,
                    :tenant_name,
                    :user_id,
                    :principal_type,
                    :created_at,
                    :total_cost_usd,
                    :budget_subject_key,
                    :attribution_subject_key,
                    :budget_period_start
                FROM outbox
                """
            ),
            {
                "handler": HANDLER_RECORD_LLM_USAGE,
                "payload": json.dumps(payload),
                "usage_event_key": payload["usage_event_key"],
                "tenant_name": payload["tenant_name"],
                "user_id": payload["user_id"],
                "principal_type": payload["principal_type"],
                "created_at": datetime.fromisoformat(payload["created_at"]),
                "total_cost_usd": exact_total_cost_usd,
                # A queued usage write carries the same subject the row will,
                # otherwise the outbox is fenced the same way the table is.
                **{
                    key: value
                    for key, value in canonical_usage_params(
                        tenant_name=payload["tenant_name"],
                        created_at=datetime.fromisoformat(payload["created_at"]),
                    ).items()
                    if key
                    in {
                        "budget_subject_key",
                        "attribution_subject_key",
                        "budget_period_start",
                    }
                },
            },
        )
        await session.commit()


@pytest.mark.asyncio
async def test_empty_state_returns_zero_totals_and_full_day_range(authed_client):
    """No events → zeros, empty breakdowns, full day range seeded."""
    async with authed_client as client:
        r = await client.get("/api/v1/admin/usage/summary?range=7d")

    assert r.status_code == 200
    body = _json_with_exact_money(r)
    assert body["range"] == "7d"

    totals = body["totals"]
    assert totals["cost_usd"] == 0.0
    assert totals["input_tokens"] == 0
    assert totals["output_tokens"] == 0
    assert totals["requests"] == 0
    assert totals["failed_requests"] == 0
    assert totals["total_tokens"] == 0
    _assert_absent(totals, SUMMARY_TOTALS_INTERNAL_FIELDS)

    budget = body["budget"]
    assert budget["tenant_cap_usd"] == 100.0
    assert budget["recorded_monthly_cost_usd"] == 0.0
    assert budget["remaining_usd"] == 100.0
    assert budget["percent_used"] == 0.0
    _assert_absent(budget, SUMMARY_BUDGET_INTERNAL_FIELDS)

    # Seven zero-rows covering today and the prior six days.
    assert len(body["by_day"]) == 7
    assert all(row["cost_usd"] == 0.0 and row["requests"] == 0 for row in body["by_day"])
    assert body["by_day"] == sorted(body["by_day"], key=lambda d: d["date"])
    assert body["by_day_model"] == []
    assert body["by_model"] == []
    assert body["by_user"] == []
    assert body["by_agent"] == []


@pytest.mark.asyncio
async def test_all_range_has_empty_by_day_when_no_events(authed_client):
    """``range=all`` returns an empty day list when the table is empty."""
    async with authed_client as client:
        r = await client.get("/api/v1/admin/usage/summary?range=all")

    assert r.status_code == 200
    assert _json_with_exact_money(r)["by_day"] == []


@pytest.mark.asyncio
async def test_usage_user_breakdown_returns_empty_state_for_user_without_events(authed_client):
    async with authed_client as client:
        r = await client.get(
            "/api/v1/admin/usage/user-breakdown",
            params={"range": "7d", "user_id": canonical_test_user_id("auth0|missing")},
        )

    assert r.status_code == 200
    body = _json_with_exact_money(r)
    assert body["range"] == "7d"
    assert body["user_id"] == canonical_test_user_id("auth0|missing")
    assert body["totals"]["cost_usd"] == pytest.approx(0.0)
    assert body["totals"]["requests"] == 0
    assert body["totals"]["total_tokens"] == 0
    assert body["by_model"] == []


@pytest.mark.asyncio
async def test_aggregation_across_days_models_users_agents(authed_client):
    """10 events split across 3 days / 2 models / 2 users / 2 agents sum correctly."""
    now = datetime.now(timezone.utc)
    day0 = now
    day1 = now - timedelta(days=1)
    day2 = now - timedelta(days=2)

    # Day 0: 4 events — Alice/MainAgent on Opus + Bob/SubAgent on Sonnet.
    for _ in range(3):
        await _insert_event(
            created_at=day0,
            user_id=canonical_test_user_id("auth0|alice"),
            agent_id="agent_main",
            agent_name="MainAgent",
            model_name="claude-opus-4-7",
            total_cost_usd=1.0,
            input_tokens=100,
            output_tokens=200,
        )
    await _insert_event(
        created_at=day0,
        user_id=canonical_test_user_id("auth0|bob"),
        agent_id="agent_sub",
        agent_name="SubAgent",
        model_name="claude-sonnet-4-5",
        total_cost_usd=0.5,
        input_tokens=50,
        output_tokens=100,
    )

    # Day 1: 3 events — all Alice/MainAgent/Opus.
    for _ in range(3):
        await _insert_event(
            created_at=day1,
            user_id=canonical_test_user_id("auth0|alice"),
            agent_id="agent_main",
            agent_name="MainAgent",
            model_name="claude-opus-4-7",
            total_cost_usd=1.0,
            input_tokens=100,
            output_tokens=200,
        )

    # Day 2: 3 events — Bob/SubAgent/Sonnet.
    for _ in range(3):
        await _insert_event(
            created_at=day2,
            user_id=canonical_test_user_id("auth0|bob"),
            agent_id="agent_sub",
            agent_name="SubAgent",
            model_name="claude-sonnet-4-5",
            total_cost_usd=0.5,
            input_tokens=50,
            output_tokens=100,
        )

    await _prepare_closed_days()
    async with authed_client as client:
        r = await client.get("/api/v1/admin/usage/summary?range=7d")

    body = _json_with_exact_money(r)
    assert r.status_code == 200
    totals = body["totals"]
    # 6 Opus events × $1 + 4 Sonnet events × $0.5 = $8.
    assert totals["cost_usd"] == pytest.approx(8.0)
    assert totals["requests"] == 10
    assert totals["failed_requests"] == 0
    # 6 Opus × 100 + 4 Sonnet × 50 = 800 input tokens.
    assert totals["input_tokens"] == 800
    assert totals["output_tokens"] == 1600

    # by_model is cost-descending.
    assert [(m["model"], m["requests"]) for m in body["by_model"]] == [
        ("claude-opus-4-7", 6),
        ("claude-sonnet-4-5", 4),
    ]
    assert body["by_model"][0]["cost_usd"] == pytest.approx(6.0)
    assert body["by_model"][1]["cost_usd"] == pytest.approx(2.0)

    # by_user is cost-descending; alice (6 × $1) beats bob (4 × $0.5).
    assert [(u["user_id"], u["requests"]) for u in body["by_user"]] == [
        (canonical_test_user_id("auth0|alice"), 6),
        (canonical_test_user_id("auth0|bob"), 4),
    ]

    # by_agent cost-descending.
    assert body["by_agent"][0]["agent_name"] == "MainAgent"
    assert body["by_agent"][0]["cost_usd"] == pytest.approx(6.0)
    assert body["by_agent"][1]["agent_name"] == "SubAgent"
    assert body["by_agent"][1]["cost_usd"] == pytest.approx(2.0)

    # by_day is ascending and the three populated days carry correct cost.
    by_day = {row["date"]: row for row in body["by_day"]}
    assert body["by_day"] == sorted(body["by_day"], key=lambda d: d["date"])
    assert by_day[day2.strftime("%Y-%m-%d")]["cost_usd"] == pytest.approx(1.5)
    assert by_day[day1.strftime("%Y-%m-%d")]["cost_usd"] == pytest.approx(3.0)
    assert by_day[day0.strftime("%Y-%m-%d")]["cost_usd"] == pytest.approx(3.5)

    by_day_model = {(row["date"], row["model"]): row for row in body["by_day_model"]}
    expected_by_day_model_costs = {
        (day2.strftime("%Y-%m-%d"), "claude-sonnet-4-5"): 1.5,
        (day1.strftime("%Y-%m-%d"), "claude-opus-4-7"): 3.0,
        (day0.strftime("%Y-%m-%d"), "claude-opus-4-7"): 3.0,
        (day0.strftime("%Y-%m-%d"), "claude-sonnet-4-5"): 0.5,
    }
    assert set(by_day_model) == set(expected_by_day_model_costs)
    for key, expected_cost_usd in expected_by_day_model_costs.items():
        assert by_day_model[key]["cost_usd"] == pytest.approx(expected_cost_usd)


@pytest.mark.asyncio
async def test_known_priced_queries_flow_to_usage_summary(authed_client, known_price_model):
    """Known token counts and test-only rates produce exact Cost tab summary values."""
    occurred_at = datetime.now(timezone.utc)
    expected_costs = []
    for spec in KNOWN_USAGE_QUERIES:
        breakdown = await _record_known_priced_query(model_name=known_price_model, created_at=occurred_at, **spec)
        expected_costs.append(breakdown["total_cost_usd"])

    # Test rates are $0.01/1K input tokens and $0.02/1K output tokens:
    # q1 = $0.010 + $0.010, q2 = $0.020 + $0.020, q3 = $0.005 + $0.060.
    assert expected_costs == [Decimal(str(value)) for value in KNOWN_EXPECTED_QUERY_COSTS]

    async with authed_client as client:
        r = await client.get("/api/v1/admin/usage/summary?range=7d")

    assert r.status_code == 200, r.text
    body = _json_with_exact_money(r)
    assert body["range"] == "7d"

    totals = body["totals"]
    expected_total_cost = Decimal(str(KNOWN_TOTAL_COST_USD))
    assert totals["cost_usd"] == expected_total_cost
    assert totals["input_tokens"] == KNOWN_TOTAL_INPUT_TOKENS
    assert totals["output_tokens"] == KNOWN_TOTAL_OUTPUT_TOKENS
    assert totals["total_tokens"] == KNOWN_TOTAL_TOKENS
    assert totals["requests"] == 3
    assert totals["failed_requests"] == 0

    model_row = body["by_model"][0]
    assert model_row["provider"] == "openai"
    assert model_row["model"] == known_price_model
    assert model_row["cost_usd"] == expected_total_cost
    assert model_row["input_tokens"] == KNOWN_TOTAL_INPUT_TOKENS
    assert model_row["output_tokens"] == KNOWN_TOTAL_OUTPUT_TOKENS
    assert model_row["requests"] == 3

    today = occurred_at.strftime("%Y-%m-%d")
    by_day = {row["date"]: row for row in body["by_day"]}
    assert by_day[today]["cost_usd"] == expected_total_cost
    assert by_day[today]["input_tokens"] == KNOWN_TOTAL_INPUT_TOKENS
    assert by_day[today]["output_tokens"] == KNOWN_TOTAL_OUTPUT_TOKENS
    assert by_day[today]["requests"] == 3

    by_day_model = {(row["date"], row["model"]): row for row in body["by_day_model"]}
    assert by_day_model[(today, known_price_model)]["cost_usd"] == expected_total_cost
    assert by_day_model[(today, known_price_model)]["input_tokens"] == KNOWN_TOTAL_INPUT_TOKENS
    assert by_day_model[(today, known_price_model)]["output_tokens"] == KNOWN_TOTAL_OUTPUT_TOKENS

    by_user = {row["user_id"]: row for row in body["by_user"]}
    assert by_user[canonical_test_user_id("auth0|alice")]["cost_usd"] == Decimal("0.06")
    assert by_user[canonical_test_user_id("auth0|alice")]["requests"] == 2
    assert by_user[canonical_test_user_id("auth0|bob")]["cost_usd"] == Decimal("0.065")
    assert by_user[canonical_test_user_id("auth0|bob")]["requests"] == 1

    by_agent = {row["agent_name"]: row for row in body["by_agent"]}
    assert by_agent["MainAgent"]["cost_usd"] == Decimal("0.085")
    assert by_agent["MainAgent"]["requests"] == 2
    assert by_agent["ResearchAgent"]["cost_usd"] == Decimal("0.04")
    assert by_agent["ResearchAgent"]["requests"] == 1

    budget = body["budget"]
    assert budget["recorded_monthly_cost_usd"] == expected_total_cost
    assert budget["remaining_usd"] == max(budget["tenant_cap_usd"] - expected_total_cost, Decimal(0))
    assert budget["percent_used"] == pytest.approx(
        float(expected_total_cost / budget["tenant_cap_usd"] * Decimal(100)) if budget["tenant_cap_usd"] > 0 else 0.0,
        abs=1e-12,
    )


@pytest.mark.asyncio
async def test_summary_by_day_model_excludes_embedding_rows(authed_client):
    await _insert_event(provider="openai", model_name="gpt-5.5", total_cost_usd=1.0)
    await _insert_event(
        provider="openai",
        model_name="text-embedding-3-small",
        total_cost_usd=0.2,
        metadata={"operation": "embedding"},
    )

    async with authed_client as client:
        r = await client.get("/api/v1/admin/usage/summary?range=7d")

    body = _json_with_exact_money(r)
    assert r.status_code == 200
    assert body["totals"]["cost_usd"] == Decimal("1.2")
    assert body["totals"]["embedding_requests"] == 1
    assert body["totals"]["embedding_cost_usd"] == Decimal("0.2")
    assert [(row["model"], row["cost_usd"]) for row in body["by_day_model"]] == [("gpt-5.5", Decimal("1"))]


@pytest.mark.asyncio
async def test_usage_summary_by_agent_prefers_explicit_usage_row_agent(authed_client):
    main_agent_id = "usage_agent_main"
    warehouse_agent_id = "usage_agent_warehouse"
    conversation_id = "usage_conv_warehouse"

    await _insert_agent_conversation(
        agent_id=warehouse_agent_id,
        agent_name="Usage Summary WarehouseAgent",
        conversation_id=conversation_id,
    )
    await _insert_event(
        agent_id=main_agent_id,
        agent_name="MainAgent",
        conversation_id=conversation_id,
        total_cost_usd=1.5,
    )

    async with authed_client as client:
        r = await client.get("/api/v1/admin/usage/summary?range=7d")

    assert r.status_code == 200, r.text
    by_agent = {row["agent_id"]: row for row in _json_with_exact_money(r)["by_agent"]}
    assert main_agent_id in by_agent
    assert warehouse_agent_id not in by_agent
    assert by_agent[main_agent_id]["agent_name"] == "MainAgent"
    assert by_agent[main_agent_id]["requests"] == 1
    assert by_agent[main_agent_id]["cost_usd"] == pytest.approx(1.5)


@pytest.mark.asyncio
async def test_usage_summary_keeps_missing_recorded_agent_unattributed(authed_client):
    conversation_agent_id = "usage_agent_warehouse"
    conversation_id = "usage_conv_warehouse"

    await _insert_agent_conversation(
        agent_id=conversation_agent_id,
        agent_name="Usage Summary WarehouseAgent",
        conversation_id=conversation_id,
    )
    await _insert_event(
        agent_id=None,
        agent_name=None,
        conversation_id=conversation_id,
        total_cost_usd=1.5,
    )

    async with authed_client as client:
        r = await client.get("/api/v1/admin/usage/summary?range=7d")

    assert r.status_code == 200, r.text
    by_agent = {row["agent_id"]: row for row in _json_with_exact_money(r)["by_agent"]}
    assert list(by_agent) == [None]
    assert by_agent[None]["requests"] == 1
    assert by_agent[None]["cost_usd"] == pytest.approx(1.5)


@pytest.mark.asyncio
async def test_reporting_bucket_cardinality_does_not_grow_with_conversations(authed_client):
    from agentflow_core.billing.usage_summary import DAILY_COLUMNS, refresh_usage_summary_day, reporting_windows_cte

    now = datetime.now(timezone.utc)
    yesterday = now.replace(hour=12, minute=0, second=0, microsecond=0) - timedelta(days=1)
    for index in range(40):
        await _insert_event(
            created_at=yesterday,
            agent_id=None,
            agent_name=None,
            conversation_id=f"detail-only-{index}",
            total_cost_usd=Decimal("0.01"),
        )
    db = await get_database()
    async with db.async_session_factory() as session:
        await refresh_usage_summary_day(session, tenant=TENANT, now=now)
        await session.commit()
    async with db.async_session_factory() as session:
        rows = (
            (
                await session.execute(
                    sa.text(
                        "SELECT dimension, count(*) AS buckets, sum(requests) AS requests "
                        "FROM usage_summary_daily WHERE tenant_name=:tenant GROUP BY dimension"
                    ),
                    {"tenant": TENANT},
                )
            )
            .mappings()
            .all()
        )
    assert len(rows) == 4
    assert all(row["buckets"] == 1 and row["requests"] == 40 for row in rows)
    assert "conversation_id" not in DAILY_COLUMNS
    assert "conversations" not in reporting_windows_cte()


@pytest.mark.asyncio
@pytest.mark.parametrize("grain", ["tail", "hourly", "daily"])
async def test_usage_attribution_preserves_recorded_identity_across_rename_and_name_reuse(
    authed_client, monkeypatch, grain
):
    """Mutable catalog/conversation state cannot relabel historical spend in either report."""
    from agentflow_core.billing.usage_summary import refresh_usage_summary_day, refresh_usage_summary_hour

    now = _freeze_usage_summary_clock(monkeypatch, datetime(2026, 11, 29, 12, 30, tzinfo=timezone.utc))
    recorded_at = now if grain == "tail" else now.replace(hour=9)
    if grain == "daily":
        recorded_at -= timedelta(days=1)
    await _insert_agent_conversation(
        agent_id="recorded_agent", agent_name="Original Agent", conversation_id="attribution_conversation"
    )
    await _insert_event(
        agent_id="recorded_agent", agent_name="Original Agent", created_at=recorded_at, total_cost_usd=2
    )
    await _insert_event(agent_id=None, agent_name="Original Agent", created_at=recorded_at, total_cost_usd=1)
    await _insert_event(agent_id=None, agent_name="System", created_at=recorded_at, total_cost_usd=Decimal("0.25"))
    await _insert_event(
        agent_id=None,
        agent_name=None,
        conversation_id="attribution_conversation",
        created_at=recorded_at,
        total_cost_usd=Decimal("0.5"),
    )
    await _insert_event(
        agent_id="recorded_agent",
        agent_name="Original Agent",
        created_at=recorded_at,
        model_name="text-embedding-3-small",
        metadata={"operation": "embedding"},
        total_cost_usd=Decimal("0.125"),
    )
    db = await get_database()
    async with db.async_session_factory() as session, session.begin():
        # UTC daily attribution and version fences must survive a non-UTC database session.
        await session.execute(sa.text("SET TIME ZONE 'America/New_York'"))
        before = (
            await session.execute(sa.text("SELECT id, agent_id, agent_name FROM llm_usage_events ORDER BY id"))
        ).all()
        await session.execute(sa.text("UPDATE agents SET name='Renamed Agent' WHERE id='recorded_agent'"))
        await session.execute(
            sa.text(
                "INSERT INTO agents (id,name,is_system_agent,archived_at) VALUES ('replacement_agent','Original "
                "Agent',false,NULL)"
            )
        )
    if grain == "daily":
        async with db.async_session_factory() as session, session.begin():
            await refresh_usage_summary_day(session, tenant=TENANT, day=recorded_at.date(), now=now)
            assert (
                await session.scalar(sa.text("SELECT sum(requests) FROM usage_summary_daily WHERE dimension='total'"))
                == 5
            )
    elif grain == "hourly":
        for _ in range(3):
            async with db.async_session_factory() as session, session.begin():
                await refresh_usage_summary_hour(session, tenant=TENANT, now=now)
    expected = {
        ("recorded_agent", "Original Agent", 1),
        (None, "Original Agent", 1),
        (None, "System", 1),
        (None, None, 1),
    }
    async with authed_client as client:
        summary = await client.get("/api/v1/admin/usage/summary?range=7d")
        metrics = await client.get("/api/v1/admin/usage/metrics?range=7d")
        assert summary.status_code == metrics.status_code == 200, (summary.text, metrics.text)
        for response in (summary, metrics):
            assert {
                (row["agent_id"], row["agent_name"], row["requests"]) for row in response.json()["by_agent"]
            } == expected
            assert response.json()["totals"]["requests"] == 5
        assert summary.json()["totals"]["cost_usd_exact"] == "3.875"
        if grain != "tail":
            table = "usage_summary_daily" if grain == "daily" else "usage_summary_hourly"
            async with db.async_session_factory() as session, session.begin():
                # A mixed worker wrote the previous name-resolving projection; never serve it.
                await session.execute(
                    sa.text(
                        f"UPDATE {table} SET projection_version=2,agent_id='replacement_agent' "
                        "WHERE dimension='agent' AND agent_id IS NULL AND agent_name='Original Agent'"
                    )
                )
            assert (await client.get("/api/v1/admin/usage/summary?range=7d")).status_code == 503
            async with db.async_session_factory() as session, session.begin():
                if grain == "daily":
                    await refresh_usage_summary_day(session, tenant=TENANT, now=now)
                else:
                    await refresh_usage_summary_hour(session, tenant=TENANT, now=now)
            rebuilt = await client.get("/api/v1/admin/usage/summary?range=7d")
            assert rebuilt.status_code == 200, rebuilt.text
            assert {
                (row["agent_id"], row["agent_name"], row["requests"]) for row in rebuilt.json()["by_agent"]
            } == expected
    async with db.async_session_factory() as session:
        assert (
            await session.execute(sa.text("SELECT id, agent_id, agent_name FROM llm_usage_events ORDER BY id"))
        ).all() == before


@pytest.mark.asyncio
async def test_by_agent_name_only_row_inside_parent_conversation_keeps_named_agent(authed_client):
    db = await get_database()
    async with db.async_session_factory() as session:
        await session.execute(
            sa.text(
                """
                INSERT INTO agents (id, name, is_system_agent, archived_at)
                VALUES
                    ('usage_agent_main', 'Usage Test MainAgent', false, NULL),
                    ('usage_agent_sub', 'Usage Test SubAgent', false, NULL)
                """
            )
        )
        await session.commit()

    await _insert_agent_conversation(
        agent_id="usage_agent_main",
        agent_name="Usage Test MainAgent",
        conversation_id="usage_conv_parent",
    )
    await _insert_event(
        agent_id=None,
        agent_name="Usage Test SubAgent",
        conversation_id="usage_conv_parent",
        total_cost_usd=1.5,
    )

    async with authed_client as client:
        r = await client.get("/api/v1/admin/usage/summary?range=7d")

    assert r.status_code == 200, r.text
    by_agent = {row["agent_id"]: row for row in _json_with_exact_money(r)["by_agent"]}
    assert set(by_agent) == {None}
    assert by_agent[None]["agent_name"] == "Usage Test SubAgent"
    assert by_agent[None]["requests"] == 1
    assert by_agent[None]["cost_usd"] == pytest.approx(1.5)


@pytest.mark.asyncio
async def test_embedding_rows_excluded_from_by_agent_but_counted_in_totals(authed_client):
    """Embedding calls are provider spend, not agent-run spend.

    They must stay in totals, by-day, and by-model so the page matches the
    provider bill, but drop out of the by-agent breakdown.
    """
    await _insert_event(agent_id="agent_main", agent_name="MainAgent", total_cost_usd=1.0)
    await _insert_event(
        agent_id="agent_main",
        agent_name="MainAgent",
        provider="openai",
        model_name="text-embedding-3-small",
        total_cost_usd=0.5,
        metadata={"operation": "embedding"},
    )

    async with authed_client as client:
        r = await client.get("/api/v1/admin/usage/summary?range=7d")

    body = _json_with_exact_money(r)
    assert r.status_code == 200
    assert body["totals"]["cost_usd"] == pytest.approx(1.5)
    assert body["totals"]["requests"] == 2
    assert body["totals"]["embedding_requests"] == 1
    assert body["totals"]["embedding_cost_usd"] == pytest.approx(0.5)
    assert sum(d["cost_usd"] for d in body["by_day"]) == pytest.approx(1.5)
    assert {(m["model"], m["requests"]) for m in body["by_model"]} == {
        ("claude-opus-4-7", 1),
        ("text-embedding-3-small", 1),
    }
    assert [(a["agent_id"], a["requests"]) for a in body["by_agent"]] == [("agent_main", 1)]
    assert body["by_agent"][0]["cost_usd"] == pytest.approx(1.0)


@pytest.mark.asyncio
async def test_range_filter_excludes_events_older_than_window(authed_client):
    """Old events fall outside ``7d`` but are included under ``all``."""
    now = datetime.now(timezone.utc)
    await _insert_event(created_at=now - timedelta(days=40), total_cost_usd=99.0)
    await _insert_event(created_at=now - timedelta(days=3), total_cost_usd=1.0)

    await _prepare_closed_days()
    async with authed_client as client:
        r_7d = await client.get("/api/v1/admin/usage/summary?range=7d")
        r_all = await client.get("/api/v1/admin/usage/summary?range=all")

    assert r_7d.status_code == 200 and r_all.status_code == 200
    assert _json_with_exact_money(r_7d)["totals"]["requests"] == 1
    assert _json_with_exact_money(r_7d)["totals"]["cost_usd"] == pytest.approx(1.0)
    assert _json_with_exact_money(r_all)["totals"]["requests"] == 2
    assert _json_with_exact_money(r_all)["totals"]["cost_usd"] == pytest.approx(100.0)


@pytest.mark.asyncio
async def test_tenant_isolation_excludes_other_tenants_events(authed_client):
    """Rows tagged with a different ``tenant_name`` must not appear in the rollup.

    Writes into the same per-tenant DB (the test fixture only spins one)
    but stamps ``tenant_name='other-tenant'`` — the endpoint's defensive
    ``WHERE tenant_name = :tenant`` filter must still exclude it.
    """
    await _insert_event(tenant=TENANT, total_cost_usd=1.0, user_id=canonical_test_user_id("auth0|alice"))
    await _insert_event(tenant=OTHER_TENANT, total_cost_usd=99.0, user_id=canonical_test_user_id("auth0|mallory"))

    async with authed_client as client:
        r = await client.get("/api/v1/admin/usage/summary?range=7d")

    body = _json_with_exact_money(r)
    assert r.status_code == 200
    assert body["totals"]["requests"] == 1
    assert body["totals"]["cost_usd"] == pytest.approx(1.0)
    user_ids = {u["user_id"] for u in body["by_user"]}
    assert user_ids == {canonical_test_user_id("auth0|alice")}


@pytest.mark.asyncio
async def test_budget_summary_ignores_live_counter_diagnostics(authed_client):
    """The Cost dashboard exposes durable recorded spend only."""

    async with authed_client as client:
        r = await client.get("/api/v1/admin/usage/summary?range=7d")

    body = _json_with_exact_money(r)
    budget = _json_with_exact_money(r)["budget"]
    assert r.status_code == 200
    assert budget["tenant_cap_usd"] == 100.0
    assert budget["recorded_monthly_cost_usd"] == pytest.approx(0.0)
    assert budget["remaining_usd"] == pytest.approx(100.0)
    assert budget["percent_used"] == pytest.approx(0.0)
    _assert_absent(body["totals"], SUMMARY_TOTALS_INTERNAL_FIELDS)
    _assert_absent(budget, SUMMARY_BUDGET_INTERNAL_FIELDS)


@pytest.mark.asyncio
async def test_budget_and_user_cap_math_use_recorded_spend_not_live_counter(authed_client):
    """Customer-facing range/month spend comes only from recorded usage rows."""
    await _insert_event(
        created_at=datetime.now(timezone.utc),
        user_id=canonical_test_user_id("auth0|alice"),
        principal_type="human",
        total_cost_usd=36.45,
    )

    async with authed_client as client:
        r = await client.get("/api/v1/admin/usage/summary?range=30d")

    body = _json_with_exact_money(r)
    assert r.status_code == 200
    budget = body["budget"]
    assert body["totals"]["cost_usd"] >= budget["recorded_monthly_cost_usd"]
    _assert_absent(body["totals"], SUMMARY_TOTALS_INTERNAL_FIELDS)
    assert budget["recorded_monthly_cost_usd"] == Decimal("36.45")
    assert budget["remaining_usd"] == Decimal("63.55")
    assert budget["percent_used"] == pytest.approx(36.45)
    _assert_absent(budget, SUMMARY_BUDGET_INTERNAL_FIELDS)

    alice = next(row for row in body["by_user"] if row["user_id"] == canonical_test_user_id("auth0|alice"))
    assert alice["cost_usd"] >= alice["recorded_monthly_cost_usd"]
    assert alice["recorded_monthly_cost_usd"] == Decimal("36.45")
    assert alice["user_cap_remaining_usd"] == Decimal("63.55")
    assert alice["user_cap_percent_used"] == pytest.approx(36.45)
    _assert_absent(alice, SUMMARY_USER_INTERNAL_FIELDS)


@pytest.mark.asyncio
async def test_budget_scoped_to_caller_tenant_not_cross_tenant(authed_client):
    """Spend recorded for another tenant must not leak into the caller's budget."""
    await _insert_event(tenant=OTHER_TENANT, total_cost_usd=99.0)

    async with authed_client as client:
        r = await client.get("/api/v1/admin/usage/summary?range=7d")

    assert r.status_code == 200
    assert _json_with_exact_money(r)["budget"]["recorded_monthly_cost_usd"] == 0.0


async def _set_report_cap(amount):
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        result = await client.put("/api/v1/admin/budget", json={"tenant_cap_usd": amount})
        assert result.status_code == 200, result.text


@pytest.mark.asyncio
async def test_budget_reflects_per_tenant_override_not_env_default(authed_client, funded_processing_tenant):
    """Setting a per-tenant cap via /admin/budget must surface in the dashboard."""
    await _set_report_cap(250)
    await _insert_event(total_cost_usd=50.0)

    async with authed_client as client:
        r = await client.get("/api/v1/admin/usage/summary?range=7d")

    budget = _json_with_exact_money(r)["budget"]
    assert r.status_code == 200
    assert budget["tenant_cap_usd"] == 250.0  # per-tenant override, not env default 100.0
    assert budget["recorded_monthly_cost_usd"] == pytest.approx(50.0)
    assert budget["remaining_usd"] == pytest.approx(200.0)
    assert budget["percent_used"] == pytest.approx(20.0)
    _assert_absent(budget, SUMMARY_BUDGET_INTERNAL_FIELDS)


@pytest.mark.asyncio
async def test_by_user_uses_recorded_monthly_spend_not_reservation_state(authed_client):
    """Per-user cost rows use durable spend and hide internal reservation state."""
    from agentflow_core.budget.user_settings import set_user_monthly_budget

    await set_user_monthly_budget(
        canonical_test_user_id("auth0|alice"), 12.5, updated_by=canonical_test_user_id("auth0|admin")
    )
    await _insert_event(user_id=canonical_test_user_id("auth0|alice"), principal_type="human", total_cost_usd=1.25)

    async with authed_client as client:
        r = await client.get("/api/v1/admin/usage/summary?range=7d")

    assert r.status_code == 200
    alice = _json_with_exact_money(r)["by_user"][0]
    assert alice["user_id"] == canonical_test_user_id("auth0|alice")
    assert alice["user_cap_usd"] == pytest.approx(12.5)
    assert alice["tenant_cap_usd"] == pytest.approx(LLM_BUDGET_PER_TENANT)
    assert alice["recorded_monthly_cost_usd"] == pytest.approx(1.25)
    assert alice["user_cap_remaining_usd"] == pytest.approx(11.25)
    assert alice["user_cap_percent_used"] == pytest.approx(10.0)
    _assert_absent(alice, SUMMARY_USER_INTERNAL_FIELDS)


@pytest.mark.asyncio
async def test_by_user_includes_current_month_spend_for_users_outside_selected_range(authed_client, monkeypatch):
    now = _freeze_usage_summary_clock(monkeypatch, datetime(2026, 7, 15, 12, 0, tzinfo=timezone.utc))
    await _insert_event(
        created_at=now - timedelta(days=10),
        user_id=canonical_test_user_id("auth0|alice"),
        principal_type="human",
        total_cost_usd=4.0,
    )
    await _insert_event(
        created_at=now - timedelta(days=1),
        user_id=canonical_test_user_id("auth0|bob"),
        principal_type="human",
        total_cost_usd=1.0,
    )

    await _prepare_closed_days()
    async with authed_client as client:
        r = await client.get("/api/v1/admin/usage/summary?range=7d")

    assert r.status_code == 200
    by_user = {row["user_id"]: row for row in _json_with_exact_money(r)["by_user"]}
    assert by_user[canonical_test_user_id("auth0|bob")]["cost_usd"] == pytest.approx(1.0)
    assert by_user[canonical_test_user_id("auth0|bob")]["recorded_monthly_cost_usd"] == pytest.approx(1.0)
    assert by_user[canonical_test_user_id("auth0|alice")]["cost_usd"] == pytest.approx(0.0)
    assert by_user[canonical_test_user_id("auth0|alice")]["requests"] == 0
    assert by_user[canonical_test_user_id("auth0|alice")]["recorded_monthly_cost_usd"] == pytest.approx(4.0)
    assert _json_with_exact_money(r)["budget"]["recorded_monthly_cost_usd"] == pytest.approx(5.0)


@pytest.mark.asyncio
async def test_by_user_preserves_exact_recorded_user_ids(authed_client):
    """Structured user ids are billing keys, so the endpoint must not repair them."""
    await _insert_event(user_id=canonical_test_user_id("auth0|alice"), total_cost_usd=1.0)
    await _insert_event(user_id=" auth0|alice ", total_cost_usd=2.0)

    async with authed_client as client:
        r = await client.get("/api/v1/admin/usage/summary?range=7d")

    assert r.status_code == 200
    by_user = {row["user_id"]: row for row in _json_with_exact_money(r)["by_user"]}
    assert by_user[canonical_test_user_id("auth0|alice")]["cost_usd"] == pytest.approx(1.0)
    assert by_user[canonical_test_user_id("auth0|alice")]["recorded_monthly_cost_usd"] == pytest.approx(1.0)
    assert by_user[canonical_test_user_id("auth0|alice")]["budget_editable"] is True
    assert by_user[" auth0|alice "]["cost_usd"] == pytest.approx(2.0)
    assert by_user[" auth0|alice "]["recorded_monthly_cost_usd"] == pytest.approx(2.0)
    assert by_user[" auth0|alice "]["budget_editable"] is False


@pytest.mark.asyncio
async def test_by_user_reports_user_and_tenant_caps_separately(app_dependency_overrides, authed_client):
    """Human and bot rows expose real spend, labels and separate caps, including unused bots."""
    from agentflow_core.budget.policy import BudgetPolicyDocument
    from agentflow_core.budget.policy_store import ensure_budget_policy_in_session
    from agentflow_core.budget.providers import tenant_budget_context
    from agentflow_core.budget.user_settings import set_user_monthly_budget
    from agentflow_core.database.migration_models import SlackBot, TeamsBot
    from agentflow_core.slack.identity import slack_bot_identity
    from agentflow_core.teams.identity import teams_bot_identity

    bot_id, unused_bot_id = uuid.uuid4(), uuid.uuid4()
    bot_principal = teams_bot_identity(TENANT, bot_id).user_id
    unused_bot_principal = slack_bot_identity(TENANT, unused_bot_id).user_id
    agent_id = f"usage-bot-agent-{uuid.uuid4().hex}"
    policy_id = f"slack-usage-{uuid.uuid4().hex}"
    context = tenant_budget_context(TENANT).model_copy(update={"policy_template_id": policy_id})
    app_dependency_overrides[get_current_user] = lambda: authenticated_principal_fixture(
        user_id=canonical_test_user_id("auth0|tenant-admin"),
        email="admin@example.com",
        tenant_name=TENANT,
        token_scopes=["agentflow:admin"],
        runtime_budget_context=context,
    )
    db = await get_database()
    async with db.async_session_factory() as session:
        await session.execute(
            sa.text(
                "INSERT INTO agents (id, name, is_system_agent, archived_at) VALUES (:id, 'Bot usage "
                "agent', false, NULL)"
            ),
            {"id": agent_id},
        )
        await ensure_budget_policy_in_session(
            session,
            policy_id=policy_id,
            default_document=BudgetPolicyDocument(
                monthly_cap_usd=10, user_budget_enabled=False, user_monthly_cap_usd=Decimal("17.25")
            ),
        )
        session.add_all(
            [
                TeamsBot(
                    id=bot_id,
                    agent_id=agent_id,
                    name="Pic",
                    microsoft_tenant_id=uuid.uuid4(),
                    client_id=uuid.uuid4(),
                    encrypted_client_secret="unused-test-value",
                ),
                SlackBot(id=unused_bot_id, agent_id=agent_id, name="Idle bot"),
            ]
        )
        await session.commit()
    await set_user_monthly_budget(
        canonical_test_user_id("auth0|alice"), 12.5, updated_by=canonical_test_user_id("auth0|admin")
    )
    await _insert_event(user_id=canonical_test_user_id("auth0|alice"), principal_type="human", total_cost_usd=1.25)
    await set_user_monthly_budget(bot_principal, Decimal("5"), updated_by=canonical_test_user_id("auth0|admin"))
    await _insert_event(user_id=bot_principal, principal_type="service", total_cost_usd=Decimal("0.75"))

    async with authed_client as client:
        r = await client.get("/api/v1/admin/usage/summary?range=7d")

    assert r.status_code == 200
    rows = {row["user_id"]: row for row in _json_with_exact_money(r)["by_user"]}
    alice = rows[canonical_test_user_id("auth0|alice")]
    bot = rows[bot_principal]
    assert bot["principal"]["display_name"] == "Pic (Teams bot)"
    assert bot["principal_type"] == "service"
    assert bot["requests"] == 1
    assert bot["cost_usd"] == Decimal("0.75")
    assert bot["recorded_monthly_cost_usd"] == Decimal("0.75")
    assert bot["budget_editable"] is True
    assert bot["user_cap_usd"] == Decimal("5")
    assert bot["tenant_cap_usd"] == Decimal("10")
    assert bot["user_cap_remaining_usd"] == Decimal("4.25")
    unused = rows[unused_bot_principal]
    assert unused["principal"]["display_name"] == "Idle bot"
    assert unused["requests"] == 0
    assert unused["cost_usd"] == 0
    assert unused["budget_editable"] is True
    assert unused["user_cap_usd"] == Decimal("17.25")
    assert unused["user_cap_remaining_usd"] == Decimal("17.25")
    assert alice["budget_editable"] is True
    assert alice["user_cap_usd"] is None
    assert alice["tenant_cap_usd"] == pytest.approx(10.0)
    assert alice["user_cap_remaining_usd"] is None
    assert alice["user_cap_percent_used"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("user_cap", [Decimal(0), Decimal(4)])
async def test_summary_uses_scoped_policy_default_for_human_without_override(
    app_dependency_overrides, authed_client, user_cap
):
    from agentflow_core.budget.policy import BudgetPolicyDocument
    from agentflow_core.budget.policy_store import ensure_budget_policy_in_session
    from agentflow_core.budget.providers import tenant_budget_context

    policy_id = f"usage-scoped-{uuid.uuid4().hex}"
    context = tenant_budget_context(TENANT).model_copy(update={"policy_template_id": policy_id})
    app_dependency_overrides[get_current_user] = lambda: authenticated_principal_fixture(
        user_id=canonical_test_user_id("auth0|tenant-admin"),
        tenant_name=TENANT,
        token_scopes=["agentflow:admin"],
        runtime_budget_context=context,
    )
    db = await get_database()
    async with db.async_session_factory() as session:
        await ensure_budget_policy_in_session(
            session,
            policy_id=policy_id,
            default_document=BudgetPolicyDocument(
                monthly_cap_usd=25, user_budget_enabled=True, user_monthly_cap_usd=user_cap
            ),
        )
        await session.commit()
    await _insert_event(user_id=canonical_test_user_id("auth0|alice"), principal_type="human", total_cost_usd=1.25)
    async with authed_client as client:
        response = await client.get("/api/v1/admin/usage/summary?range=7d")
    assert response.status_code == 200, response.text
    alice = _json_with_exact_money(response)["by_user"][0]
    assert alice["tenant_cap_usd"] == 25
    assert alice["user_cap_usd"] == user_cap
    assert alice["user_cap_remaining_usd"] == max(user_cap - Decimal("1.25"), 0)
    assert alice["user_cap_percent_used"] == (31.25 if user_cap else 0.0)


@pytest.mark.asyncio
async def test_by_user_blank_user_id_does_not_load_budget_override(authed_client):
    """Malformed blank attribution should not turn the summary endpoint into a 500."""
    await _insert_event(user_id="   ", principal_type="human", total_cost_usd=1.25)

    async with authed_client as client:
        r = await client.get("/api/v1/admin/usage/summary?range=7d")

    assert r.status_code == 200
    row = _json_with_exact_money(r)["by_user"][0]
    assert row["user_id"] is None
    assert row["user_cap_usd"] is None
    assert row["user_cap_remaining_usd"] is None
    assert row["user_cap_percent_used"] is None
    assert row["recorded_monthly_cost_usd"] == pytest.approx(0.0)


@pytest.mark.asyncio
async def test_failed_requests_counted_but_cost_still_rolls_into_total(authed_client):
    """``success=false`` rows bump ``failed_requests`` and still contribute cost."""
    await _insert_event(success=True, total_cost_usd=1.0)
    await _insert_event(success=False, total_cost_usd=0.25)
    await _insert_event(success=False, total_cost_usd=0.25)

    async with authed_client as client:
        r = await client.get("/api/v1/admin/usage/summary?range=7d")

    totals = _json_with_exact_money(r)["totals"]
    assert r.status_code == 200
    assert totals["requests"] == 3
    assert totals["failed_requests"] == 2
    assert totals["cost_usd"] == pytest.approx(1.5)


@pytest.mark.asyncio
async def test_total_tokens_does_not_double_count_cached_or_reasoning(authed_client):
    """``total_tokens`` is ``input + output``; cached/reasoning are subsets, not addends."""
    # input_tokens carries the prompt-cache subsets; output_tokens carries reasoning.
    await _insert_event(
        input_tokens=1000,
        output_tokens=500,
        cached_tokens=400,  # subset of input_tokens
        cache_write_tokens=100,  # subset of input_tokens
        reasoning_tokens=200,  # subset of output_tokens
    )

    async with authed_client as client:
        r = await client.get("/api/v1/admin/usage/summary?range=7d")

    totals = _json_with_exact_money(r)["totals"]
    assert r.status_code == 200
    assert totals["input_tokens"] == 1000
    assert totals["output_tokens"] == 500
    assert totals["cached_tokens"] == 400
    assert totals["cache_write_tokens"] == 100
    assert totals["reasoning_tokens"] == 200
    # 1000 + 500 = 1500, NOT 1000 + 500 + 400 + 100 + 200 = 2200.
    assert totals["total_tokens"] == 1500
    body = r.json()
    for section in ("by_model", "by_day_model"):
        assert len(body[section]) == 1
        assert body[section][0]["reasoning_tokens"] == 200
        assert body[section][0]["is_embedding"] is False
        assert body[section][0]["cached_tokens"] == 400
        assert body[section][0]["cache_write_tokens"] == 100
        assert body[section][0]["cache_hit_rate"] == pytest.approx(0.4)


@pytest.mark.asyncio
async def test_model_efficiency_separates_embedding_and_llm_usage_for_the_same_model(authed_client):
    """Embedding input must never inflate prompt-cache denominators or LLM model rows."""
    await _insert_event(
        input_tokens=1000, output_tokens=500, cached_tokens=400, cache_write_tokens=100, reasoning_tokens=200
    )
    await _insert_event(input_tokens=9000, output_tokens=0, metadata={"operation": "embedding"})
    async with authed_client as client:
        response = await client.get("/api/v1/admin/usage/summary?range=7d")
    assert response.status_code == 200, response.text
    body = response.json()
    models = {row["is_embedding"]: row for row in body["by_model"]}
    assert len(body["by_model"]) == 2
    assert models[False]["input_tokens"] == 1000
    assert models[False]["cache_hit_rate"] == pytest.approx(0.4)
    assert models[False]["reasoning_tokens"] == 200
    assert models[True]["input_tokens"] == 9000
    assert body["by_day_model"] == [{"date": row["date"], **models[False]} for row in body["by_day_model"]]
    assert sum(row["input_tokens"] for row in body["by_day_model"]) == 1000


@pytest.mark.asyncio
async def test_execution_metrics_do_not_feed_cost_summary_when_usage_events_are_empty(authed_client):
    """Execution metrics alone must not create recorded spend."""
    now = datetime.now(timezone.utc)
    await _insert_execution_metric(
        timestamp=now,
        user_id=canonical_test_user_id("auth0|alice"),
        agent_id="usage_agent_main",
        agent_name="Usage Test MainAgent",
        model_name="claude-opus-4-7",
        input_tokens=100,
        output_tokens=200,
        total_cost_usd=1.25,
    )
    await _insert_execution_metric(
        timestamp=now - timedelta(days=1),
        user_id=canonical_test_user_id("auth0|bob"),
        agent_id="usage_agent_sub",
        agent_name="Usage Test SubAgent",
        model_name="claude-sonnet-4-5",
        input_tokens=50,
        output_tokens=80,
        total_cost_usd=0.75,
    )

    async with authed_client as client:
        r = await client.get("/api/v1/admin/usage/summary?range=7d")

    body = _json_with_exact_money(r)
    assert r.status_code == 200
    assert body["totals"]["cost_usd"] == pytest.approx(0.0)
    assert body["totals"]["input_tokens"] == 0
    assert body["totals"]["output_tokens"] == 0
    assert body["totals"]["requests"] == 0
    _assert_absent(body["totals"], SUMMARY_TOTALS_INTERNAL_FIELDS)
    assert body["by_model"] == []
    assert body["by_user"] == []
    assert body["by_agent"] == []
    assert body["budget"]["recorded_monthly_cost_usd"] == pytest.approx(0.0)
    _assert_absent(body["budget"], SUMMARY_BUDGET_INTERNAL_FIELDS)


@pytest.mark.asyncio
async def test_execution_metrics_do_not_stack_on_usage_events(authed_client, monkeypatch):
    """Cost summary counts provider usage events, not execution-metric estimates."""
    now = _freeze_usage_summary_clock(monkeypatch, datetime(2026, 7, 15, 12, 0, tzinfo=timezone.utc))
    await _insert_execution_metric(timestamp=now - timedelta(days=2), total_cost_usd=2.0)
    await _insert_event(created_at=now - timedelta(days=1), total_cost_usd=3.0)
    await _insert_execution_metric(timestamp=now, total_cost_usd=99.0)

    await _prepare_closed_days()
    async with authed_client as client:
        r = await client.get("/api/v1/admin/usage/summary?range=7d")

    assert r.status_code == 200
    totals = _json_with_exact_money(r)["totals"]
    assert totals["requests"] == 1
    assert totals["cost_usd"] == pytest.approx(3.0)
    _assert_absent(totals, SUMMARY_TOTALS_INTERNAL_FIELDS)
    budget = _json_with_exact_money(r)["budget"]
    assert budget["recorded_monthly_cost_usd"] == pytest.approx(3.0)
    _assert_absent(budget, SUMMARY_BUDGET_INTERNAL_FIELDS)


@pytest.mark.asyncio
async def test_usage_events_endpoint_returns_paginated_durable_events(authed_client):
    await _insert_event(
        user_id=canonical_test_user_id("auth0|alice"), model_name="claude-opus-4-7", total_cost_usd=1.25
    )
    await _insert_event(
        user_id=canonical_test_user_id("auth0|bob"), model_name="claude-sonnet-4-5", total_cost_usd=0.75
    )

    async with authed_client as client:
        r = await client.get("/api/v1/admin/usage/events?range=7d&limit=1&offset=0")
        body = _json_with_exact_money(r)
        assert r.status_code == 200
        assert body["total"] is None
        assert body["offset"] == 0
        assert body["limit"] == 1
        assert body["has_more"] is True
        assert body["next_cursor"]
        assert len(body["events"]) == 1
        assert body["events"][0]["pricing_version"] == "2026-04-23"

        await _insert_event(
            user_id=canonical_test_user_id("auth0|newer"),
            model_name="newer-than-first-page",
            total_cost_usd=9.0,
        )
        second = await client.get(
            "/api/v1/admin/usage/events",
            params={"range": "7d", "limit": 1, "cursor": body["next_cursor"]},
        )

    second_body = second.json()
    assert second.status_code == 200
    assert second_body["events"][0]["id"] != body["events"][0]["id"]
    assert second_body["events"][0]["model_name"] != "newer-than-first-page"


@pytest.mark.asyncio
async def test_usage_event_exports_keep_immutable_total_separate_from_adjustments(authed_client):
    event_id = await _insert_event(
        model_name="adjusted-event",
        input_cost_usd=Decimal("1.25"),
        output_cost_usd=Decimal("0"),
        total_cost_usd=Decimal("1.25"),
    )
    await _insert_adjustment(usage_event_id=event_id, amount_usd=Decimal("-0.25"))

    async with authed_client as client:
        response = await client.get("/api/v1/admin/usage/events?range=7d")
        csv_response = await client.get("/api/v1/admin/usage/events.csv?range=7d")

    assert response.status_code == 200, response.text
    event = next(item for item in response.json()["events"] if item["model_name"] == "adjusted-event")
    assert event["input_cost_usd_exact"] == "1.25"
    assert event["output_cost_usd_exact"] == "0"
    assert event["adjustments_usd_exact"] == "-0.25"
    assert event["total_cost_usd_exact"] == "1.25"

    csv_event = next(
        row for row in csv.DictReader(io.StringIO(csv_response.text)) if row["model_name"] == "adjusted-event"
    )
    assert Decimal(csv_event["input_cost_usd"]) == Decimal("1.25")
    assert Decimal(csv_event["adjustments_usd"]) == Decimal("-0.25")
    assert Decimal(csv_event["total_cost_usd"]) == Decimal("1.25")


@pytest.mark.asyncio
async def test_usage_events_cursor_is_bound_to_filters(authed_client):
    await _insert_event(provider="openai", model_name="gpt-5.5", total_cost_usd=1.0)
    await _insert_event(provider="openai", model_name="gpt-5.4", total_cost_usd=1.0)

    async with authed_client as client:
        first = await client.get(
            "/api/v1/admin/usage/events",
            params={"range": "7d", "limit": 1, "provider": "openai"},
        )
        cursor = first.json()["next_cursor"]
        mismatched = await client.get(
            "/api/v1/admin/usage/events",
            params={"range": "7d", "limit": 1, "provider": "anthropic", "cursor": cursor},
        )

    assert first.status_code == 200
    assert cursor
    assert mismatched.status_code == 400
    assert mismatched.json()["detail"] == "Invalid or mismatched usage-events cursor."


@pytest.mark.asyncio
async def test_usage_user_breakdown_aggregates_selected_user_by_model(authed_client):
    now = datetime.now(timezone.utc)
    await _insert_event(
        created_at=now - timedelta(days=1),
        user_id=canonical_test_user_id("auth0|alice"),
        provider="openai",
        model_name="gpt-5.5",
        input_tokens=100,
        output_tokens=50,
        total_cost_usd=1.25,
    )
    await _insert_event(
        created_at=now - timedelta(days=1),
        user_id=canonical_test_user_id("auth0|alice"),
        provider="anthropic",
        model_name="claude-sonnet-4-5",
        input_tokens=200,
        output_tokens=75,
        total_cost_usd=2.0,
    )
    await _insert_event(
        created_at=now - timedelta(days=1),
        user_id=canonical_test_user_id("auth0|bob"),
        provider="openai",
        model_name="gpt-5.5",
        total_cost_usd=99.0,
    )
    await _insert_event(
        created_at=now - timedelta(days=40),
        user_id=canonical_test_user_id("auth0|alice"),
        provider="xai",
        model_name="grok-4",
        total_cost_usd=50.0,
    )

    async with authed_client as client:
        r = await client.get(
            "/api/v1/admin/usage/user-breakdown",
            params={"range": "7d", "user_id": canonical_test_user_id("auth0|alice")},
        )

    body = _json_with_exact_money(r)
    assert r.status_code == 200
    assert body["user_id"] == canonical_test_user_id("auth0|alice")
    assert body["totals"]["cost_usd"] == pytest.approx(3.25)
    assert body["totals"]["requests"] == 2
    assert body["totals"]["input_tokens"] == 300
    assert body["totals"]["output_tokens"] == 125
    _assert_absent(body["totals"], SUMMARY_TOTALS_INTERNAL_FIELDS)
    assert [(row["provider"], row["model"], row["cost_usd"]) for row in body["by_model"]] == [
        ("anthropic", "claude-sonnet-4-5", pytest.approx(2.0)),
        ("openai", "gpt-5.5", pytest.approx(1.25)),
    ]


@pytest.mark.asyncio
async def test_usage_events_csv_export(authed_client):
    await _insert_event(
        user_id=canonical_test_user_id("auth0|alice"), model_name="claude-opus-4-7", total_cost_usd=1.25
    )

    async with authed_client as client:
        r = await client.get("/api/v1/admin/usage/events.csv?range=7d")

    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/csv")
    assert "model_name" in r.text
    assert "total_cost_usd" in r.text
    assert "pricing_basis" in r.text
    assert "metadata" in r.text
    assert "claude-opus-4-7" in r.text


@pytest.mark.asyncio
async def test_usage_events_csv_export_neutralizes_formula_cells(authed_client):
    await _insert_event(
        user_id="=cmd|' /C calc'!A0",
        agent_name="@malicious-agent",
        model_name="+malicious-model",
        total_cost_usd=1.25,
    )

    async with authed_client as client:
        r = await client.get("/api/v1/admin/usage/events.csv?range=7d")

    assert r.status_code == 200
    row = next(csv.DictReader(io.StringIO(r.text)))
    assert row["user_id"] == "'=cmd|' /C calc'!A0"
    assert row["agent_name"] == "'@malicious-agent"
    assert row["model_name"] == "'+malicious-model"


@pytest.mark.asyncio
async def test_summary_compares_calendar_windows_without_embedding_cache_dilution(authed_client, monkeypatch):
    """Protect prior-window boundaries, exact spend, weighted LLM cache rates, and history's missing baseline."""
    _freeze_usage_summary_clock(monkeypatch, datetime(2026, 5, 15, 12, tzinfo=timezone.utc))
    for day, cost, input_tokens, cached_tokens, output_tokens in (
        (datetime(2026, 5, 14, tzinfo=timezone.utc), 2, 1000, 700, 400),
        (datetime(2026, 4, 15, tzinfo=timezone.utc), 1, 500, 100, 200),
    ):
        await _insert_event(
            created_at=day,
            total_cost_usd=cost,
            input_tokens=input_tokens,
            cached_tokens=cached_tokens,
            output_tokens=output_tokens,
        )
        await _insert_event(
            created_at=day,
            total_cost_usd=cost,
            input_tokens=input_tokens * 10,
            output_tokens=0,
            metadata={"operation": "embedding"},
        )
    await _insert_event(created_at=datetime(2026, 3, 16, tzinfo=timezone.utc), total_cost_usd=999)
    await _prepare_closed_days()
    async with authed_client as client:
        response = await client.get("/api/v1/admin/usage/summary?range=30d")
        assert response.status_code == 200, response.text
        comparison = response.json()["comparison"]
        assert comparison["previous_since"].startswith("2026-03-17T00:00:00")
        assert comparison["previous_until"].startswith("2026-04-16T00:00:00")
        assert comparison["previous_month_until"].startswith("2026-04-16T00:00:00")
        assert comparison["cost_percent_change"] == 100
        assert comparison["requests_percent_change"] == 0
        assert comparison["input_tokens_percent_change"] == 100
        assert comparison["output_tokens_percent_change"] == 100
        assert comparison["monthly_cost_percent_change"] == 100
        assert comparison["cache_hit_rate_change_pp"] == pytest.approx(50)
        response = await client.get("/api/v1/admin/usage/summary?range=all")
        assert response.status_code == 200, response.text
        history = response.json()["comparison"]
        assert history["previous_since"] is None
        assert history["cost_percent_change"] is None
        assert history["cache_hit_rate_change_pp"] is None


@pytest.mark.asyncio
async def test_summary_comparison_has_no_infinite_change_from_zero_baseline(authed_client):
    await _insert_event(input_tokens=100, cached_tokens=0)
    async with authed_client as client:
        response = await client.get("/api/v1/admin/usage/summary?range=7d")
    assert response.status_code == 200, response.text
    comparison = response.json()["comparison"]
    assert comparison["cost_percent_change"] is None
    assert comparison["requests_percent_change"] is None
    assert comparison["cache_hit_rate_change_pp"] is None


@pytest.mark.asyncio
async def test_channel_reporting_batches_active_roster_and_inactive_ids_without_cross_tenant_labels():
    from agentflow_core.database.migration_models import SlackBot, TeamsBot
    from agentflow_core.identity.channel_reporting import load_channel_principal_displays
    from agentflow_core.slack.identity import slack_bot_identity
    from agentflow_core.slack.reporting import SLACK_REPORTING_SOURCE
    from agentflow_core.teams.identity import teams_bot_identity
    from agentflow_core.teams.reporting import TEAMS_REPORTING_SOURCE

    sources = (SLACK_REPORTING_SOURCE, TEAMS_REPORTING_SOURCE)
    db = await get_database()
    agent_id = "channel-reporting-" + uuid.uuid4().hex
    bot_ids = [uuid.uuid4() for _ in range(48)]
    agent_ids = [f"{agent_id}-{i}" for i in range(48)]
    identities = [
        (slack_bot_identity if i < 24 else teams_bot_identity)(TENANT, bot_id).user_id
        for i, bot_id in enumerate(bot_ids)
    ]
    active = {identity for i, identity in enumerate(identities) if i % 2 == 0}
    async with db.async_session_factory() as session:
        await session.execute(
            sa.text("INSERT INTO agents (id,name,is_system_agent,archived_at) VALUES (:id,:id,false,NULL)"),
            [{"id": id_} for id_ in agent_ids],
        )
        session.add_all(
            [
                SlackBot(id=id_, agent_id=agent_ids[i], name=f"Slack {i}", is_active=i % 2 == 0)
                for i, id_ in enumerate(bot_ids[:24])
            ]
            + [
                TeamsBot(
                    id=id_,
                    agent_id=agent_ids[i + 24],
                    name=f"Teams {i}",
                    enabled=i % 2 == 0,
                    microsoft_tenant_id=uuid.uuid4(),
                    client_id=uuid.uuid4(),
                    encrypted_client_secret="unused",
                )
                for i, id_ in enumerate(bot_ids[24:])
            ]
        )
        await session.commit()

    statements = []

    def capture(_conn, _cursor, statement, _params, _context, _many):
        statements.append(statement)

    sa.event.listen(sa.engine.Engine, "before_cursor_execute", capture)
    try:
        async with db.async_session_factory() as session:
            assert (
                await load_channel_principal_displays(
                    session, tenant=TENANT, principal_ids=[], sources=(), include_roster=True
                )
                == {}
            )
            assert statements == []
            foreign = slack_bot_identity(OTHER_TENANT, bot_ids[1]).user_id
            assert (
                await load_channel_principal_displays(
                    session, sources=sources, tenant=TENANT, principal_ids=[foreign, canonical_test_user_id("human")]
                )
                == {}
            )
            assert statements == []
            for requested in ([identities[1]], identities):
                statements.clear()
                result = await load_channel_principal_displays(
                    session,
                    sources=sources,
                    tenant=TENANT,
                    principal_ids=[*requested, *requested, foreign, slack_bot_identity(TENANT, uuid.uuid4()).user_id],
                )
                assert set(result) == set(requested)
                assert len(statements) == 1
                assert statements[0].lstrip().startswith("SELECT")
                assert "UNION ALL" in statements[0]
            statements.clear()
            roster = await load_channel_principal_displays(
                session, sources=sources, tenant=TENANT, principal_ids=[], include_roster=True
            )
            assert set(roster) == active
            assert len(statements) == 1
            assert roster[identities[0]].display_name == "Slack 0"
            assert roster[identities[24]].display_name == "Teams 0 (Teams bot)"
            expanded = await load_channel_principal_displays(
                session,
                sources=sources,
                tenant=TENANT,
                principal_ids=[identities[1], identities[25]],
                include_roster=True,
            )
            assert set(expanded) == active | {identities[1], identities[25]}
            assert expanded[identities[1]].display_name == "Slack 1"
            assert expanded[identities[25]].display_name == "Teams 1 (Teams bot)"
            statements.clear()
            with pytest.raises(PermissionError, match="authenticated tenant database"):
                await load_channel_principal_displays(
                    session, sources=sources, tenant=OTHER_TENANT, principal_ids=[], include_roster=True
                )
            assert statements == []
    finally:
        sa.event.remove(sa.engine.Engine, "before_cursor_execute", capture)
