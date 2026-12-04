import asyncio
from collections import defaultdict
from contextlib import suppress
from datetime import datetime
from types import SimpleNamespace
from typing import cast
import uuid

from fastapi import FastAPI, HTTPException
from httpx import ASGITransport, AsyncClient
import pytest
import sqlalchemy as sa
from sqlalchemy.exc import SQLAlchemyError

import app.endpoints.usage as usage_endpoint
from app.endpoints.usage import (
    _USAGE_METRICS_QUERY_CONCURRENCY,
    _USAGE_ROWS_CTE,
    _csv_safe_cell,
    _execute_usage_metric_query_batch,
    _failed_execution_call_case,
    _history_since,
    _sub_agent_calls_cte,
    _successful_execution_flag_expr,
    _tool_call_rows_cte,
    _usage_user_id,
    get_usage_metrics,
)
from app.middleware.auth0_middleware import AuthenticatedPrincipal
from framework.database import PostgreSQLDatabase
from framework.database.connection import set_current_tenant
from framework.database.migration_models import ConversationPart
from framework.database.tenant_registry import TenantDatabaseRegistry, TenantDatabaseRegistrySettings
from framework.services.execution_contract import (
    EXECUTION_RESPONSE_PART_ID_SUFFIX,
    TERMINAL_OUTCOME_APPROVAL_TIMEOUT,
)
from framework.slack.identity import slack_bot_identity
from framework.teams.identity import teams_bot_identity
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id


class _FakeMetricRows:
    def __init__(self, payload: object) -> None:
        self.payload = payload

    def mappings(self) -> "_FakeMetricRows":
        return self

    def one(self) -> object:
        return self.payload

    def all(self) -> object:
        return self.payload

    def __iter__(self):
        return iter(cast(list[dict[str, object]], self.payload))


class _FakeMetricSession:
    def __init__(self, db: "_FakeMetricDb") -> None:
        self.db = db

    async def __aenter__(self) -> "_FakeMetricSession":
        return self

    async def __aexit__(self, *_args: object) -> None:
        self.db.sessions_closed += 1

    async def execute(self, _statement: sa.TextClause, params: dict[str, object]) -> _FakeMetricRows:
        name = (
            "bot_profiles"
            if "slack_ids" in params and "teams_ids" in params
            else "profiles"
            if "ids" in params
            else str(params.get("name", "blocked"))
        )
        self.db.active += 1
        self.db.peak = max(self.db.peak, self.db.active)
        try:
            if failure := self.db.failures.get(name):
                raise failure
            if name == "profiles":
                self.db.profile_read_started.set()
            if self.db.wait_for_release or name in self.db.blocked_queries:
                if self.db.active == _USAGE_METRICS_QUERY_CONCURRENCY:
                    self.db.at_concurrency_limit.set()
                await self.db.release_queries.wait()
            return _FakeMetricRows(self.db.payloads[name])
        finally:
            self.db.active -= 1


class _FakeMetricDb:
    def __init__(self) -> None:
        self.active = 0
        self.peak = 0
        self.sessions_opened = 0
        self.sessions_closed = 0
        self.payloads: dict[str, object] = {}
        self.failures: dict[str, Exception] = {}
        self.wait_for_release = False
        self.blocked_queries: set[str] = set()
        self.profile_read_started = asyncio.Event()
        self.at_concurrency_limit = asyncio.Event()
        self.release_queries = asyncio.Event()

    def async_session_factory(self) -> _FakeMetricSession:
        self.sessions_opened += 1
        return _FakeMetricSession(self)


def _metric_http_app(monkeypatch: pytest.MonkeyPatch, db: _FakeMetricDb, *, reports: int = 1) -> FastAPI:
    principal = authenticated_principal_fixture(user_id="report-owner", tenant_name="tenant")
    completed = 0
    batches_finished = asyncio.Event()

    async def named_database_results(database, specs, *, interactive=False):
        nonlocal completed
        tagged = []
        for name, _statement, _params, mode in specs:
            if mode == "one":
                db.payloads[name] = defaultdict(int)
            elif name == "request_metrics":
                db.payloads.setdefault(name, [defaultdict(int)])
            elif name == "usage_by_user":
                db.payloads.setdefault(name, [defaultdict(int, user_id=principal.user_id, principal_type="human")])
            else:
                db.payloads.setdefault(name, [])
            tagged.append((name, sa.text("SELECT 1"), {"name": name}, mode))
        if interactive:
            result = await _execute_usage_metric_query_batch(database, tagged, interactive=True)
        else:
            result = await _execute_usage_metric_query_batch(database, tagged)
        completed += 1
        if completed == reports:
            batches_finished.set()
        await batches_finished.wait()
        return result

    async def allow_admin(_user: AuthenticatedPrincipal, *, detail: str) -> None:
        pass

    async def get_db() -> PostgreSQLDatabase:
        return cast(PostgreSQLDatabase, db)

    async def verified_principal():
        set_current_tenant(principal.tenant_name)
        return principal

    db.payloads["profiles"] = []
    monkeypatch.setattr(usage_endpoint, "require_tenant_admin_principal", allow_admin)
    monkeypatch.setattr(usage_endpoint, "get_database", get_db)
    monkeypatch.setattr(usage_endpoint, "_execute_usage_metric_query_batch", named_database_results)
    app = FastAPI()
    app.include_router(usage_endpoint.router, prefix="/api/v1")
    app.dependency_overrides[usage_endpoint.resolve_scoped_budget_principal] = verified_principal
    return app


def test_failed_execution_call_case_counts_only_failed_status() -> None:
    sql = _failed_execution_call_case()

    assert "COALESCE(status, '') = 'failed'" in sql
    assert "cancelled" not in sql
    assert "error_info" not in sql


def test_failed_execution_call_case_applies_table_alias() -> None:
    sql = _failed_execution_call_case("cp")

    assert "COALESCE(cp.status, '') = 'failed'" in sql
    assert "cancelled" not in sql
    assert "error_info" not in sql


def test_successful_execution_flag_excludes_approval_timeout_and_unexecuted() -> None:
    sql = _successful_execution_flag_expr(request_alias="req", response_alias="resp")

    assert "COALESCE(req.status, '') = 'completed'" in sql
    assert TERMINAL_OUTCOME_APPROVAL_TIMEOUT in sql
    assert "resp.output_data->>'executed'" in sql
    assert "IS DISTINCT FROM 'false'" in sql


def test_execution_success_rate_uses_only_classified_success_and_failure_counts() -> None:
    assert usage_endpoint._execution_success_rate(successful_calls=1, failed_calls=1) == 50.0
    assert usage_endpoint._execution_success_rate(successful_calls=1, failed_calls=0) == 100.0
    assert usage_endpoint._execution_success_rate(successful_calls=0, failed_calls=0) is None


def test_tool_call_rows_cte_joins_response_parts_for_success_classification() -> None:
    sql = _tool_call_rows_cte()

    assert "AS is_successful" in sql
    assert f"req.id || '{EXECUTION_RESPONSE_PART_ID_SUFFIX}'" in sql
    assert TERMINAL_OUTCOME_APPROVAL_TIMEOUT in sql


def test_conversation_part_error_info_persists_none_as_sql_null() -> None:
    assert ConversationPart.error_info.type.none_as_null is True


def test_history_since_converts_aware_timestamp_to_naive_utc() -> None:
    since = datetime.fromisoformat("2026-07-13T03:00:00+03:00")

    assert _history_since(since) == datetime(2026, 7, 13)
    assert _history_since(since).tzinfo is None


def test_sub_agent_calls_cte_does_not_select_error_info() -> None:
    assert "error_info" not in _sub_agent_calls_cte()


def test_tool_call_rows_cte_uses_duration_fallback() -> None:
    sql = _tool_call_rows_cte()

    assert "duration_ms::double precision" in sql
    assert "req.completed_at - req.started_at" in sql


@pytest.mark.asyncio
@pytest.mark.parametrize("request_count", [1, 5])
async def test_usage_metrics_overlapping_requests_share_database_capacity(
    monkeypatch: pytest.MonkeyPatch, request_count: int
) -> None:
    monkeypatch.setattr(usage_endpoint, "_USAGE_METRICS_SHARED_GATE", True)
    fake_db = _FakeMetricDb()
    fake_db.wait_for_release = True
    specs = []
    for idx in range(_USAGE_METRICS_QUERY_CONCURRENCY * 2):
        name = f"metric_{idx}"
        fake_db.payloads[name] = {"name": name} if idx % 2 == 0 else [{"name": name}]
        specs.append((name, sa.text("SELECT 1"), {"name": name}, "one" if idx % 2 == 0 else "all"))

    batches = [
        asyncio.create_task(_execute_usage_metric_query_batch(cast(PostgreSQLDatabase, fake_db), specs))
        for _ in range(request_count)
    ]
    try:
        await asyncio.wait_for(fake_db.at_concurrency_limit.wait(), timeout=5)
        assert fake_db.peak == _USAGE_METRICS_QUERY_CONCURRENCY
        assert fake_db.sessions_opened == _USAGE_METRICS_QUERY_CONCURRENCY
    finally:
        fake_db.release_queries.set()
        results = await asyncio.gather(*batches)

    for rows in results:
        assert rows["metric_0"] == {"name": "metric_0"}
        assert rows["metric_1"] == [{"name": "metric_1"}]
    assert fake_db.peak == _USAGE_METRICS_QUERY_CONCURRENCY
    assert fake_db.sessions_opened == fake_db.sessions_closed == _USAGE_METRICS_QUERY_CONCURRENCY * request_count


@pytest.mark.asyncio
@pytest.mark.parametrize("shared_gate", [False, True], ids=["default", "shared_gate"])
async def test_usage_metrics_report_is_not_queued_behind_another_report_by_default(
    monkeypatch: pytest.MonkeyPatch, shared_gate: bool
) -> None:
    monkeypatch.setattr(usage_endpoint, "_USAGE_METRICS_SHARED_GATE", shared_gate)
    fake_db = _FakeMetricDb()
    fake_db.wait_for_release = True
    specs = []
    for idx in range(_USAGE_METRICS_QUERY_CONCURRENCY * 2):
        name = f"metric_{idx}"
        fake_db.payloads[name] = {"name": name}
        specs.append((name, sa.text("SELECT 1"), {"name": name}, "one"))

    async def queries_running(count: int) -> None:
        while fake_db.active != count:
            await asyncio.sleep(0)

    slow = asyncio.create_task(_execute_usage_metric_query_batch(cast(PostgreSQLDatabase, fake_db), specs))
    try:
        await asyncio.wait_for(fake_db.at_concurrency_limit.wait(), timeout=5)
        # The first report holds four queries that do not finish.
        second = asyncio.create_task(_execute_usage_metric_query_batch(cast(PostgreSQLDatabase, fake_db), specs))
        try:
            if shared_gate:
                with pytest.raises(asyncio.TimeoutError):
                    await asyncio.wait_for(queries_running(_USAGE_METRICS_QUERY_CONCURRENCY * 2), timeout=0.2)
                assert fake_db.active == _USAGE_METRICS_QUERY_CONCURRENCY
            else:
                # As before the gate existed, the second report runs its own queries.
                await asyncio.wait_for(queries_running(_USAGE_METRICS_QUERY_CONCURRENCY * 2), timeout=5)
        finally:
            fake_db.release_queries.set()
            results = await asyncio.wait_for(asyncio.gather(slow, second), timeout=5)
    finally:
        fake_db.release_queries.set()
        await asyncio.gather(slow, return_exceptions=True)

    assert results == [{name: {"name": name} for name, *_ in specs}] * 2
    assert fake_db.peak == _USAGE_METRICS_QUERY_CONCURRENCY * (1 if shared_gate else 2)
    assert fake_db.sessions_opened == fake_db.sessions_closed == _USAGE_METRICS_QUERY_CONCURRENCY * 2


@pytest.mark.asyncio
@pytest.mark.parametrize("configured_deadline", [None, 15])
async def test_usage_metrics_slow_overlapping_reports_fail_only_with_a_configured_deadline(
    monkeypatch: pytest.MonkeyPatch, configured_deadline: float | None
) -> None:
    # With the shared gate four of the five reports are queued behind it.
    monkeypatch.setattr(usage_endpoint, "_USAGE_METRICS_SHARED_GATE", True)
    fake_db = _FakeMetricDb()
    fake_db.wait_for_release = True
    specs = []
    for idx in range(_USAGE_METRICS_QUERY_CONCURRENCY * 2):
        name = f"metric_{idx}"
        fake_db.payloads[name] = {"name": name}
        specs.append((name, sa.text("SELECT 1"), {"name": name}, "one"))

    # Any configured deadline expires at once, so every report here is "too
    # slow" for it. No deadline (the default) must leave the reports alone.
    def expiring_timeout(seconds: float | None) -> asyncio.Timeout:
        return asyncio.timeout(None if seconds is None else 0)

    monkeypatch.setattr(usage_endpoint, "asyncio", SimpleNamespace(**(vars(asyncio) | {"timeout": expiring_timeout})))
    if configured_deadline is not None:
        monkeypatch.setattr(usage_endpoint, "_USAGE_METRICS_DEADLINE_SECONDS", configured_deadline)

    batches = [
        asyncio.create_task(_execute_usage_metric_query_batch(cast(PostgreSQLDatabase, fake_db), specs))
        for _ in range(5)
    ]
    try:
        await asyncio.wait_for(fake_db.at_concurrency_limit.wait(), timeout=5)
        # Four reports are still queued behind the gate; let a deadline fire.
        await asyncio.sleep(0.05)
    finally:
        fake_db.release_queries.set()
        results = await asyncio.wait_for(asyncio.gather(*batches, return_exceptions=True), timeout=5)

    if configured_deadline is None:
        assert results == [{name: {"name": name} for name, *_ in specs}] * 5
        assert fake_db.sessions_opened == _USAGE_METRICS_QUERY_CONCURRENCY * 5
    else:
        assert [(type(result), getattr(result, "status_code", None)) for result in results] == [
            (HTTPException, 504)
        ] * 5
        assert all(result.headers == {"Retry-After": "30"} for result in results)
    assert fake_db.active == 0
    assert fake_db.peak == _USAGE_METRICS_QUERY_CONCURRENCY
    assert fake_db.sessions_opened == fake_db.sessions_closed


class _FakeTenantDatabase(_FakeMetricDb):
    """A ``_FakeMetricDb`` the tenant registry can own."""

    engine = None

    def __init__(self) -> None:
        super().__init__()
        self._factory = self._raw_session
        self.queries_per_session: list[int] = []

    @property
    def async_session_factory(self):  # type: ignore[override]
        return self._factory

    def install_session_factory(self, factory) -> None:
        self._factory = factory

    def _raw_session(self) -> _FakeMetricSession:
        self.sessions_opened += 1
        self.queries_per_session.append(0)
        session = _FakeMetricSession(self)
        index = len(self.queries_per_session) - 1
        execute = session.execute

        async def counted(statement: sa.TextClause, params: dict[str, object]) -> _FakeMetricRows:
            self.queries_per_session[index] += 1
            return await execute(statement, params)

        session.execute = counted  # type: ignore[method-assign]
        return session

    async def initialize(self) -> None:
        pass

    async def close(self) -> None:
        pass


@pytest.mark.asyncio
@pytest.mark.parametrize("managed", [True, False], ids=["managed_registry", "plain_pool"])
async def test_usage_metrics_report_holds_a_managed_lease_for_one_query_and_a_pool_session_for_two(
    managed: bool,
) -> None:
    registry = TenantDatabaseRegistry(
        create_database=lambda _tenant: _FakeTenantDatabase(),
        max_instances=1,
        settings=TenantDatabaseRegistrySettings(enabled=managed),
    )
    fake_db = cast(_FakeTenantDatabase, await registry.get_or_create("tenant"))
    specs = []
    for idx in range(28):
        name = f"metric_{idx}"
        fake_db.payloads[name] = {"name": name}
        specs.append((name, sa.text("SELECT 1"), {"name": name}, "one"))

    try:
        rows = await _execute_usage_metric_query_batch(cast(PostgreSQLDatabase, fake_db), specs)
    finally:
        await registry.shutdown()

    assert rows == {name: {"name": name} for name, *_ in specs}
    assert fake_db.sessions_opened == fake_db.sessions_closed
    assert fake_db.peak <= _USAGE_METRICS_QUERY_CONCURRENCY
    if managed:
        # A managed lease is what other sessions wait on for admission (and
        # fail after the admission timeout): one query per lease, 28 leases,
        # as before queries shared a session.
        assert fake_db.queries_per_session == [1] * 28
    else:
        assert fake_db.queries_per_session == [2] * 14


@pytest.mark.asyncio
async def test_usage_metrics_busy_tenant_does_not_block_another_database() -> None:
    databases = [_FakeMetricDb(), _FakeMetricDb()]
    batches = []
    for db in databases:
        db.wait_for_release = True
        db.payloads["metric"] = {"requests": 123}
        batches.append(
            asyncio.create_task(
                _execute_usage_metric_query_batch(
                    cast(PostgreSQLDatabase, db),
                    [("metric", sa.text("SELECT 1"), {"name": "metric"}, "one")] * _USAGE_METRICS_QUERY_CONCURRENCY,
                )
            )
        )
    try:
        await asyncio.wait_for(asyncio.gather(*(db.at_concurrency_limit.wait() for db in databases)), timeout=5)
        assert [db.active for db in databases] == [4, 4]
    finally:
        for db in databases:
            db.release_queries.set()
        results = await asyncio.gather(*batches)
    assert results == [{"metric": {"requests": 123}}] * 2


@pytest.mark.asyncio
@pytest.mark.parametrize("stop", ["deadline", "cancel"])
@pytest.mark.parametrize("stage", ["metric_queries", "principal_profiles"])
async def test_usage_metrics_http_request_releases_sessions_when_stopped(
    monkeypatch: pytest.MonkeyPatch, stop: str, stage: str
) -> None:
    db = _FakeMetricDb()
    db.wait_for_release = stage == "metric_queries"
    db.blocked_queries = {"profiles"}
    deadline = asyncio.timeout(None)

    def controlled_timeout(seconds: float | None) -> asyncio.Timeout:
        # The deadline is opt-in; a disconnect must clean up without one.
        assert seconds == (15 if stop == "deadline" else None)
        return deadline

    if stop == "deadline":
        monkeypatch.setattr(usage_endpoint, "_USAGE_METRICS_DEADLINE_SECONDS", 15)
    monkeypatch.setattr(usage_endpoint, "asyncio", SimpleNamespace(**(vars(asyncio) | {"timeout": controlled_timeout})))

    app = _metric_http_app(monkeypatch, db)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        request = asyncio.create_task(client.get("/api/v1/admin/usage/metrics?range=all"))
        try:
            started = db.at_concurrency_limit if stage == "metric_queries" else db.profile_read_started
            await asyncio.wait_for(started.wait(), timeout=5)
            if stop == "deadline":
                # A deadline incorrectly closed before enrichment must still
                # finish the report, so the HTTP status exposes the failure.
                with suppress(RuntimeError):
                    deadline.reschedule(0)
                db.release_queries.set()
                response = await asyncio.wait_for(request, timeout=5)
                assert response.status_code == 504
                assert response.json() == {"detail": "Usage reporting is taking too long. Please retry."}
                assert response.headers["Retry-After"] == "30"
            else:
                request.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await request
            assert db.active == 0
            assert db.sessions_opened == db.sessions_closed
            if stage == "metric_queries":
                assert db.sessions_opened == _USAGE_METRICS_QUERY_CONCURRENCY
        finally:
            request.cancel()
            db.release_queries.set()
            await asyncio.gather(request, return_exceptions=True)


async def test_usage_metrics_enriches_principals_within_checkout_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    db = _FakeMetricDb()
    bot_id = uuid.UUID("ec1a40e7-fef3-4c5f-88ef-a83bfbcda646")
    bot_principal = slack_bot_identity("tenant", bot_id).user_id
    teams_id = uuid.UUID("ec1a40e7-fef3-4c5f-88ef-a83bfbcda647")
    teams_principal = teams_bot_identity("tenant", teams_id).user_id
    human_principal = canonical_test_user_id("report-owner")
    activity_only = teams_bot_identity("tenant", uuid.uuid4()).user_id
    db.payloads["conversations_by_user"] = [{"user_id": activity_only, "conversations": 2}]
    db.payloads["usage_by_user"] = [
        defaultdict(int, user_id=human_principal, principal_type="human", requests=2),
        defaultdict(int, user_id=bot_principal, principal_type="service", requests=3),
        defaultdict(int, user_id=teams_principal, principal_type="service", requests=4),
        defaultdict(int, user_id="ordinary-service", principal_type="service", requests=1),
    ]
    db.payloads["bot_profiles"] = [
        {"id": bot_id, "name": "Alec", "provider": "slack-bot"},
        {"id": teams_id, "name": "Pic", "provider": "teams-bot"},
    ]
    monkeypatch.setattr(usage_endpoint, "sessions_are_admission_leases", lambda _db: True)
    app = _metric_http_app(monkeypatch, db)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/api/v1/admin/usage/metrics?range=7d")

    assert response.status_code == 200
    rows = {row["user_id"]: row for row in response.json()["by_user"]}
    assert rows[bot_principal]["requests"] == 3
    assert rows[bot_principal]["principal"]["display_name"] == "Alec"
    assert rows[bot_principal]["principal"]["kind"] == "service"
    assert rows[teams_principal]["requests"] == 4
    assert rows[teams_principal]["principal"]["display_name"] == "Pic (Teams bot)"
    assert rows[teams_principal]["principal"]["kind"] == "service"
    assert rows[human_principal]["requests"] == 2
    assert rows["ordinary-service"]["requests"] == 1
    assert rows["ordinary-service"]["principal"] is None
    assert rows[activity_only]["requests"] == 0
    assert rows[activity_only]["conversations"] == 2
    assert rows[activity_only]["principal_type"] == "service"
    assert rows[activity_only]["principal"]["kind"] == "service"
    assert db.profile_read_started.is_set()
    assert db.sessions_opened == db.sessions_closed == 21


async def test_usage_principal_reads_share_the_reporting_connection_limit(monkeypatch: pytest.MonkeyPatch):
    db = _FakeMetricDb()
    db.blocked_queries = {"profiles"}
    monkeypatch.setattr(usage_endpoint, "_USAGE_METRICS_SHARED_GATE", True)
    app = _metric_http_app(monkeypatch, db, reports=8)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        requests = [asyncio.create_task(client.get("/api/v1/admin/usage/metrics?range=all")) for _ in range(8)]
        try:
            await asyncio.wait_for(db.at_concurrency_limit.wait(), timeout=5)
            assert db.peak == _USAGE_METRICS_QUERY_CONCURRENCY
        finally:
            db.release_queries.set()
            responses = await asyncio.gather(*requests)
        assert all(response.status_code == 200 for response in responses)
        assert db.active == 0
        assert db.sessions_opened == db.sessions_closed


@pytest.mark.asyncio
async def test_usage_metrics_query_batch_includes_query_name_on_sql_errors() -> None:
    fake_db = _FakeMetricDb()
    fake_db.failures["broken_metric"] = SQLAlchemyError("boom")
    fake_db.wait_for_release = True

    with pytest.raises(RuntimeError, match="Usage metric query 'broken_metric' failed"):
        await _execute_usage_metric_query_batch(
            cast(PostgreSQLDatabase, fake_db),
            [
                ("broken_metric", sa.text("SELECT 1"), {"name": "broken_metric"}, "one"),
                ("waiting_metric", sa.text("SELECT 1"), {"name": "waiting_metric"}, "one"),
            ],
        )
    assert fake_db.active == 0
    assert fake_db.sessions_opened == fake_db.sessions_closed


@pytest.mark.asyncio
async def test_usage_metrics_query_batch_does_not_report_driver_timeout_as_reporting_deadline() -> None:
    fake_db = _FakeMetricDb()
    fake_db.failures["unreachable_metric"] = TimeoutError("driver connect timed out")
    fake_db.wait_for_release = True

    # Not HTTPException(504): no reporting deadline has expired.
    with pytest.raises(TimeoutError, match="driver connect timed out"):
        await _execute_usage_metric_query_batch(
            cast(PostgreSQLDatabase, fake_db),
            [
                ("unreachable_metric", sa.text("SELECT 1"), {"name": "unreachable_metric"}, "one"),
                ("waiting_metric", sa.text("SELECT 1"), {"name": "waiting_metric"}, "one"),
            ],
        )
    assert fake_db.active == 0
    assert fake_db.sessions_opened == fake_db.sessions_closed


@pytest.mark.asyncio
async def test_usage_metrics_endpoint_returns_http_error_when_metric_batch_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured_latency_sql: list[str] = []

    async def allow_admin(_current_user: AuthenticatedPrincipal, *, detail: str) -> None:
        assert detail == "Tenant admin permission required for usage metrics."

    async def fake_get_database() -> PostgreSQLDatabase:
        return cast(PostgreSQLDatabase, object())

    async def fail_batch(_db: object, specs: list[tuple[str, object, object, object]]) -> dict[str, object]:
        statements = {name: str(statement) for name, statement, _params, _mode in specs}
        captured_latency_sql.append(statements["latency_totals"])
        raise RuntimeError("Usage metric query 'usage_totals' failed")

    monkeypatch.setattr(usage_endpoint, "require_tenant_admin_principal", allow_admin)
    monkeypatch.setattr(usage_endpoint, "get_database", fake_get_database)
    monkeypatch.setattr(usage_endpoint, "_execute_usage_metric_query_batch", fail_batch)

    with pytest.raises(HTTPException) as exc_info:
        await get_usage_metrics(
            range_="7d",
            top_limit=100,
            current_user=authenticated_principal_fixture(
                user_id=canonical_test_user_id("auth0|admin"),
                email="admin@example.com",
                tenant_name="tenant",
            ),
        )

    assert exc_info.value.status_code == 500
    assert exc_info.value.detail == "Failed to load usage metrics"
    assert len(captured_latency_sql) == 1
    latency_sql = captured_latency_sql[0]
    assert "SELECT DISTINCT call_id" not in latency_sql
    assert "FROM conversation_parts sa_lookup" in latency_sql
    assert "sa_lookup.part_type = 'sub_agent_request'" in latency_sql
    assert "sa_lookup.conversation_id = cp.conversation_id" in latency_sql
    assert "sa_lookup.call_id = cp.parent_call_id" in latency_sql
    assert "sa_lookup.call_id IS NOT NULL" in latency_sql
    assert "cp.parent_call_id IS NULL" in latency_sql
    assert "cp.completed_at IS NOT NULL" in latency_sql


def test_usage_rows_cte_flags_embedding_operations() -> None:
    assert "COALESCE(event.metadata ->> 'operation', '') = 'embedding' AS is_embedding" in _USAGE_ROWS_CTE
    assert "FALSE AS is_embedding" not in _USAGE_ROWS_CTE


def test_usage_rows_cte_uses_recorded_usage_user_id() -> None:
    assert "user_id" in _USAGE_ROWS_CTE
    assert "c.owner_user_id AS user_id" not in _USAGE_ROWS_CTE
    assert "c.user_id" not in _USAGE_ROWS_CTE


def test_usage_rows_cte_bounds_adjustment_aggregation_to_requested_window() -> None:
    adjustment_cte = _USAGE_ROWS_CTE.split("usage_rows AS", 1)[0]

    assert "JOIN llm_usage_events adjusted_event" in adjustment_cte
    assert "adjusted_event.tenant_name = :tenant" in adjustment_cte
    assert "adjusted_event.created_at >= :since" in adjustment_cte


def test_usage_user_id_preserves_exact_recorded_value() -> None:
    assert _usage_user_id(None) is None
    assert _usage_user_id("") is None
    assert _usage_user_id(canonical_test_user_id("auth0|alice")) == canonical_test_user_id("auth0|alice")
    assert _usage_user_id(" auth0|alice ") == " auth0|alice "


def test_usage_user_id_rejects_non_string_values() -> None:
    with pytest.raises(TypeError, match="usage user_id must be str or None"):
        _usage_user_id(123)


def test_csv_safe_cell_neutralizes_formula_prefixes() -> None:
    assert _csv_safe_cell("=cmd|' /C calc'!A0") == "'=cmd|' /C calc'!A0"
    assert _csv_safe_cell("  @SUM(A1:A2)") == "'  @SUM(A1:A2)"
    assert _csv_safe_cell("plain text") == "plain text"
    assert _csv_safe_cell(42) == 42


@pytest.mark.asyncio
async def test_skill_usage_does_not_queue_behind_slow_bulk_history(monkeypatch: pytest.MonkeyPatch):
    """The drill-in must render while a full-history dashboard still holds its bulk leases."""
    db = _FakeMetricDb()
    db.blocked_queries = {"bulk"}
    db.payloads["bulk"] = {"calls": 1}
    db.payloads["skill_usage"] = [
        {
            "skill_name": "brand",
            "file_path": None,
            "calls": 1,
            "successful_reads": 1,
            "failed_calls": 0,
            "listings": 0,
            "searches": 0,
            "other_calls": 0,
        }
    ]
    monkeypatch.setattr(usage_endpoint, "_USAGE_METRICS_SHARED_GATE", True)
    bulk = asyncio.create_task(
        _execute_usage_metric_query_batch(
            cast(PostgreSQLDatabase, db),
            [("bulk", sa.text("SELECT 1"), {"name": "bulk"}, "one")] * _USAGE_METRICS_QUERY_CONCURRENCY,
        )
    )
    try:
        await asyncio.wait_for(db.at_concurrency_limit.wait(), timeout=5)
        app = _metric_http_app(monkeypatch, db)
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await asyncio.wait_for(client.get("/api/v1/admin/usage/metrics/skills?range=all"), timeout=1)
        assert response.status_code == 200, response.text
        assert response.json()["rows"] == db.payloads["skill_usage"]
        assert not bulk.done()
        assert db.peak == _USAGE_METRICS_QUERY_CONCURRENCY + 1
    finally:
        db.release_queries.set()
        await bulk
    assert db.active == 0
    assert db.sessions_opened == db.sessions_closed
