import asyncio
from datetime import datetime
from typing import cast

from fastapi import HTTPException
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
    _usage_rows_by_agent_select,
    _usage_user_id,
    get_usage_metrics,
)
from app.middleware.auth0_middleware import AuthenticatedPrincipal
from framework.database import DatabaseInterface
from framework.database.migration_models import ConversationPart
from framework.services.execution_contract import (
    EXECUTION_RESPONSE_PART_ID_SUFFIX,
    TERMINAL_OUTCOME_APPROVAL_TIMEOUT,
)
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


class _FakeMetricSession:
    def __init__(self, db: "_FakeMetricDb") -> None:
        self.db = db

    async def __aenter__(self) -> "_FakeMetricSession":
        return self

    async def __aexit__(self, *_args: object) -> None:
        return None

    async def execute(self, _statement: sa.TextClause, params: dict[str, object]) -> _FakeMetricRows:
        name = str(params["name"])
        self.db.active += 1
        self.db.peak = max(self.db.peak, self.db.active)
        try:
            if failure := self.db.failures.get(name):
                raise failure
            if self.db.wait_for_release:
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
        self.payloads: dict[str, object] = {}
        self.failures: dict[str, SQLAlchemyError] = {}
        self.wait_for_release = False
        self.at_concurrency_limit = asyncio.Event()
        self.release_queries = asyncio.Event()

    def async_session_factory(self) -> _FakeMetricSession:
        self.sessions_opened += 1
        return _FakeMetricSession(self)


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
async def test_usage_metrics_query_batch_runs_with_bounded_concurrency() -> None:
    fake_db = _FakeMetricDb()
    fake_db.wait_for_release = True
    specs = []
    for idx in range(_USAGE_METRICS_QUERY_CONCURRENCY * 2):
        name = f"metric_{idx}"
        fake_db.payloads[name] = {"name": name} if idx % 2 == 0 else [{"name": name}]
        specs.append((name, sa.text("SELECT 1"), {"name": name}, "one" if idx % 2 == 0 else "all"))

    batch_task = asyncio.create_task(_execute_usage_metric_query_batch(cast(DatabaseInterface, fake_db), specs))
    await fake_db.at_concurrency_limit.wait()

    assert fake_db.active == _USAGE_METRICS_QUERY_CONCURRENCY
    assert fake_db.peak == _USAGE_METRICS_QUERY_CONCURRENCY
    assert fake_db.sessions_opened == _USAGE_METRICS_QUERY_CONCURRENCY

    fake_db.release_queries.set()
    rows = await batch_task

    assert rows["metric_0"] == {"name": "metric_0"}
    assert rows["metric_1"] == [{"name": "metric_1"}]
    assert fake_db.peak == _USAGE_METRICS_QUERY_CONCURRENCY
    assert fake_db.sessions_opened == len(specs)


@pytest.mark.asyncio
async def test_usage_metrics_query_batch_includes_query_name_on_sql_errors() -> None:
    fake_db = _FakeMetricDb()
    fake_db.failures["broken_metric"] = SQLAlchemyError("boom")

    with pytest.raises(RuntimeError, match="Usage metric query 'broken_metric' failed"):
        await _execute_usage_metric_query_batch(
            cast(DatabaseInterface, fake_db),
            [("broken_metric", sa.text("SELECT 1"), {"name": "broken_metric"}, "one")],
        )


@pytest.mark.asyncio
async def test_usage_metrics_endpoint_returns_http_error_when_metric_batch_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured_latency_sql: list[str] = []

    async def allow_admin(_current_user: AuthenticatedPrincipal, *, detail: str) -> None:
        assert detail == "Tenant admin permission required for usage metrics."

    async def fake_get_database() -> DatabaseInterface:
        return cast(DatabaseInterface, object())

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


def test_usage_rows_by_agent_select_resolves_conversation_then_id_then_name() -> None:
    sql = _usage_rows_by_agent_select("COUNT(*) AS requests", "requests DESC")

    assert "LEFT JOIN conversations c ON c.id = usage_rows.conversation_id" in sql
    # Explicit row attribution wins, then the id of the same-named agent for
    # rows that only resolved an agent name. The owning conversation's agent is
    # only a fallback when no explicit id/name attribution was recorded.
    assert "WHEN usage_rows.agent_id IS NOT NULL THEN usage_rows.agent_id" in sql
    assert "WHEN named_agent.id IS NOT NULL THEN named_agent.id" in sql
    assert "WHEN usage_rows.agent_name IS NOT NULL THEN NULL" in sql
    assert "ELSE c.agent_id" in sql
    assert "lower(named_agent.name) = usage_rows.agent_name_lookup_key" in sql
    assert "resolved_agent.id AS agent_id" in sql
    assert "LEFT JOIN agents agent ON agent.id = resolved_agent.id" in sql
    assert "GROUP BY" in sql
    assert "COALESCE(resolved_agent.id, usage_rows.agent_name, 'unattributed')" in sql


def test_usage_rows_by_agent_select_excludes_embedding_operations() -> None:
    sql = _usage_rows_by_agent_select("COUNT(*) AS requests", "requests DESC")

    assert "WHERE NOT usage_rows.is_embedding" in sql


def test_usage_rows_cte_flags_embedding_operations() -> None:
    assert "COALESCE(event.metadata ->> 'operation', '') = 'embedding' AS is_embedding" in _USAGE_ROWS_CTE
    assert "FALSE AS is_embedding" not in _USAGE_ROWS_CTE


def test_usage_rows_cte_exposes_case_insensitive_agent_name_lookup_key() -> None:
    assert "lower(event.agent_name) AS agent_name_lookup_key" in _USAGE_ROWS_CTE
    assert "lower(a.name) AS agent_name_lookup_key" not in _USAGE_ROWS_CTE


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
