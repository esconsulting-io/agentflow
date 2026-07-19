from __future__ import annotations

from datetime import datetime, timezone
import importlib.util
from pathlib import Path
import re
import sys
from types import SimpleNamespace
from typing import Any

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[3]
SCRIPT_PATH = PROJECT_ROOT / "scripts" / "report_database_query_telemetry.py"
SPEC = importlib.util.spec_from_file_location("report_database_query_telemetry", SCRIPT_PATH)
assert SPEC is not None and SPEC.loader is not None
telemetry = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = telemetry
SPEC.loader.exec_module(telemetry)

pytestmark = pytest.mark.unit


class _Cursor:
    def __init__(self, tenant: str, statements: list[tuple[str, object]]) -> None:
        self._tenant = tenant
        self._statements = statements
        self._rows: list[tuple[Any, ...]] = []

    def execute(self, statement: str, parameters: object = None) -> None:
        self._statements.append((statement, parameters))
        if statement == telemetry._EXTENSION_STATUS_SQL:
            self._rows = [(self._tenant, True, True, True)]
        elif statement == telemetry._COLLECTOR_STATUS_SQL:
            self._rows = [(datetime(2026, 7, 19, tzinfo=timezone.utc), 3600, 2)]
        else:
            self._rows = [("-42", 120, 1500.5, 900, 800, 200, 3, 4)]

    def fetchone(self) -> tuple[Any, ...] | None:
        return self._rows[0] if self._rows else None

    def fetchall(self) -> list[tuple[Any, ...]]:
        return self._rows

    def __enter__(self) -> _Cursor:
        return self

    def __exit__(self, *exc_info: object) -> None:
        return None


class _Connection:
    def __init__(self, tenant: str, statements: list[tuple[str, object]]) -> None:
        self._tenant = tenant
        self._statements = statements

    def cursor(self) -> _Cursor:
        return _Cursor(self._tenant, self._statements)

    def __enter__(self) -> _Connection:
        return self

    def __exit__(self, *exc_info: object) -> None:
        return None


class _Connector:
    def __init__(self) -> None:
        self.calls: list[str] = []
        self.statements: list[tuple[str, object]] = []

    def __call__(self, tenant: str, _env: dict[str, str]) -> _Connection:
        self.calls.append(tenant)
        return _Connection(tenant, self.statements)


def test_report_is_bounded_tenant_scoped_and_excludes_query_text() -> None:
    connector = _Connector()

    report = telemetry.collect_query_telemetry(
        ["tenant-one"],
        options=telemetry.ReportOptions(limit=10, min_calls=7),
        env={"DATABASE_URL": "postgresql://db.example/root"},
        connector=connector,
    )

    assert report["ok"] is True
    assert connector.calls == ["tenant-one"]
    assert report["privacy"] == {
        "query_text_included": False,
        "bind_values_included": False,
        "runtime_instrumentation_enabled": False,
    }
    assert report["tenants"][0]["collector_reset_at"] == "2026-07-19T00:00:00Z"
    assert report["tenants"][0]["statements"] == [
        {
            "query_id": "-42",
            "calls": 120,
            "calls_per_second": 0.033333,
            "total_exec_time_ms": 1500.5,
            "mean_exec_time_ms": 12.504,
            "rows": 900,
            "rows_per_call": 7.5,
            "shared_blocks_hit": 800,
            "shared_blocks_read": 200,
            "shared_block_cache_hit_ratio": 0.8,
            "temp_blocks_read": 3,
            "temp_blocks_written": 4,
        }
    ]
    metric_statement, parameters = connector.statements[-1]
    assert parameters == {"limit": 10, "min_calls": 7}
    assert re.search(r"\bquery\b", metric_statement, flags=re.IGNORECASE) is None
    assert "database.oid = statistics.dbid" in metric_statement
    assert "LIMIT %(limit)s" in metric_statement


def test_public_collector_normalizes_and_deduplicates_tenants_before_connecting() -> None:
    connector = _Connector()

    report = telemetry.collect_query_telemetry(
        [" Tenant-One ", "tenant-one", "TENANT-TWO"],
        env={"DATABASE_URL": "postgresql://db.example/root"},
        connector=connector,
    )

    assert report["ok"] is True
    assert report["tenant_count"] == 2
    assert connector.calls == ["tenant-one", "tenant-two"]
    assert [tenant_report["tenant"] for tenant_report in report["tenants"]] == ["tenant-one", "tenant-two"]


def test_public_collector_enforces_the_tenant_limit_after_normalization() -> None:
    tenants = [f"tenant-{index}" for index in range(telemetry.MAX_TENANTS + 1)]

    with pytest.raises(ValueError, match=f"At most {telemetry.MAX_TENANTS} tenants"):
        telemetry.collect_query_telemetry(tenants, env={})


def test_report_requires_explicit_tenant_selection() -> None:
    with pytest.raises(ValueError, match="Select tenants"):
        telemetry.resolve_selected_tenants(None, env={})

    assert telemetry.resolve_selected_tenants(None, env={"TENANT_NAMES": "tenant-one, tenant-two"}) == [
        "tenant-one",
        "tenant-two",
    ]


def test_missing_extension_fails_closed_without_reading_statement_metrics() -> None:
    class MissingExtensionCursor(_Cursor):
        def execute(self, statement: str, parameters: object = None) -> None:
            self._statements.append((statement, parameters))
            self._rows = [(self._tenant, False, False, True)]

    class MissingExtensionConnection(_Connection):
        def cursor(self) -> MissingExtensionCursor:
            return MissingExtensionCursor(self._tenant, self._statements)

    connector = _Connector()

    def connect(tenant: str, _env: dict[str, str]) -> MissingExtensionConnection:
        return MissingExtensionConnection(tenant, connector.statements)

    report = telemetry.collect_query_telemetry(["tenant-one"], connector=connect, env={})

    assert report["ok"] is False
    assert report["tenants"][0]["errors"] == [
        {"check": "extension", "message": "pg_stat_statements is not installed for this tenant"}
    ]
    assert len(connector.statements) == 1


def test_collection_errors_are_redacted() -> None:
    def connect(_tenant: str, _env: dict[str, str]) -> Any:
        raise RuntimeError("connection failed password=supersecret")

    report = telemetry.collect_query_telemetry(["tenant-one"], connector=connect, env={})

    message = report["tenants"][0]["errors"][0]["message"]
    assert "supersecret" not in message
    assert "password=[REDACTED]" in message


def test_default_connector_enforces_read_only_timeouts(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, dict[str, object]]] = []

    def connect(database_url: str, **kwargs: object) -> object:
        calls.append((database_url, kwargs))
        return object()

    monkeypatch.setitem(sys.modules, "psycopg", SimpleNamespace(connect=connect))

    telemetry._default_tenant_connector("tenant-one", {"DATABASE_URL": "postgresql://db.example/root"})

    assert calls == [
        (
            "postgresql://db.example/tenant-one",
            {
                "connect_timeout": 5,
                "options": (
                    "-c default_transaction_read_only=on "
                    "-c statement_timeout=10000 "
                    "-c idle_in_transaction_session_timeout=15000"
                ),
            },
        )
    ]
