#!/usr/bin/env python3
"""Report bounded, tenant-scoped pg_stat_statements aggregates without query text."""

from __future__ import annotations

import argparse
from collections.abc import Callable, Mapping, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import os
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

from framework.security.redaction import redact_text
from framework.tenant_discovery import (
    TENANT_LIST_ENV_VARS,
    build_tenant_database_url,
    dedupe_tenants,
    normalize_tenant_name,
    parse_tenant_list,
)

PROJECT_ROOT = Path(__file__).resolve().parents[1]
REPORT_NAME = "database_query_telemetry"
DEFAULT_LIMIT = 20
MAX_LIMIT = 100
MAX_TENANTS = 100
DEFAULT_MIN_CALLS = 5

_EXTENSION_STATUS_SQL = """
SELECT
    current_database(),
    EXISTS (
        SELECT 1
        FROM pg_catalog.pg_extension
        WHERE extname = 'pg_stat_statements'
    ),
    EXISTS (
        SELECT 1
        FROM pg_catalog.pg_extension AS extension
        JOIN pg_catalog.pg_namespace AS namespace ON namespace.oid = extension.extnamespace
        WHERE extension.extname = 'pg_stat_statements'
          AND namespace.nspname = 'public'
    ),
    'pg_stat_statements' = ANY (
        string_to_array(
            replace(COALESCE(current_setting('shared_preload_libraries', true), ''), ' ', ''),
            ','
        )
    )
"""

_COLLECTOR_STATUS_SQL = """
SELECT stats_reset, EXTRACT(EPOCH FROM clock_timestamp() - stats_reset)::bigint, dealloc
FROM public.pg_stat_statements_info
"""

_TOP_STATEMENTS_SQL = """
WITH current_database_oid AS (
    SELECT oid
    FROM pg_catalog.pg_database
    WHERE datname = current_database()
),
aggregated AS (
    SELECT
        statistics.queryid,
        SUM(statistics.calls)::bigint AS calls,
        SUM(statistics.total_exec_time)::double precision AS total_exec_time_ms,
        SUM(statistics.rows)::bigint AS rows,
        SUM(statistics.shared_blks_hit)::bigint AS shared_blocks_hit,
        SUM(statistics.shared_blks_read)::bigint AS shared_blocks_read,
        SUM(statistics.temp_blks_read)::bigint AS temp_blocks_read,
        SUM(statistics.temp_blks_written)::bigint AS temp_blocks_written
    FROM public.pg_stat_statements AS statistics
    JOIN current_database_oid AS database ON database.oid = statistics.dbid
    WHERE statistics.queryid IS NOT NULL
      AND statistics.queryid <> 0
    GROUP BY statistics.queryid
    HAVING SUM(statistics.calls) >= %(min_calls)s
)
SELECT
    queryid::text,
    calls,
    total_exec_time_ms,
    rows,
    shared_blocks_hit,
    shared_blocks_read,
    temp_blocks_read,
    temp_blocks_written
FROM aggregated
ORDER BY total_exec_time_ms DESC, calls DESC, queryid
LIMIT %(limit)s
"""

TenantConnector = Callable[[str, Mapping[str, str]], AbstractContextManager[Any]]


@dataclass(frozen=True)
class ReportOptions:
    """Bounded query telemetry selection."""

    limit: int = DEFAULT_LIMIT
    min_calls: int = DEFAULT_MIN_CALLS

    def __post_init__(self) -> None:
        if not 1 <= self.limit <= MAX_LIMIT:
            raise ValueError(f"limit must be between 1 and {MAX_LIMIT}")
        if self.min_calls < 1:
            raise ValueError("min_calls must be at least 1")


def _default_tenant_connector(tenant: str, env: Mapping[str, str]) -> AbstractContextManager[Any]:
    """Open a bounded tenant connection whose transactions are server-enforced read-only."""
    import psycopg

    database_url = build_tenant_database_url(tenant, env=env)
    return psycopg.connect(
        database_url,
        connect_timeout=5,
        options=(
            "-c default_transaction_read_only=on "
            "-c statement_timeout=10000 "
            "-c idle_in_transaction_session_timeout=15000"
        ),
    )


def resolve_selected_tenants(
    explicit_tenants: Sequence[str] | None,
    *,
    env: Mapping[str, str] | None = None,
) -> list[str]:
    """Resolve only explicitly selected tenants; never scan every connectable database."""
    env_map = os.environ if env is None else env
    if explicit_tenants:
        tenants = dedupe_tenants(normalize_tenant_name(tenant) for tenant in explicit_tenants)
    else:
        tenant_override = env_map.get("TENANT", "").strip()
        if tenant_override:
            tenants = [normalize_tenant_name(tenant_override)]
        else:
            tenants = []
            for env_var in TENANT_LIST_ENV_VARS:
                raw_tenant_list = env_map.get(env_var, "").strip()
                if raw_tenant_list:
                    tenants = parse_tenant_list(raw_tenant_list)
                    break

    if not tenants:
        raise ValueError("Select tenants with --tenant, TENANT, TENANT_NAMES, or TENANT_DATABASES")
    if len(tenants) > MAX_TENANTS:
        raise ValueError(f"At most {MAX_TENANTS} tenants may be reported at once")
    return tenants


def _safe_error(exc: BaseException) -> str:
    return redact_text(f"{type(exc).__name__}: {exc}")


def _isoformat_utc(value: Any) -> str:
    if not isinstance(value, datetime):
        raise TypeError("pg_stat_statements_info.stats_reset did not return a timestamp")
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _rounded_ratio(numerator: int | float, denominator: int | float) -> float | None:
    if denominator <= 0:
        return None
    return round(numerator / denominator, 6)


def _statement_metric(row: Sequence[Any], *, stats_age_seconds: int) -> dict[str, Any]:
    query_id, calls, total_exec_time_ms, rows, shared_hits, shared_reads, temp_reads, temp_writes = row
    call_count = int(calls)
    total_time = float(total_exec_time_ms)
    row_count = int(rows)
    shared_hit_count = int(shared_hits)
    shared_read_count = int(shared_reads)
    return {
        "query_id": str(query_id),
        "calls": call_count,
        "calls_per_second": _rounded_ratio(call_count, stats_age_seconds),
        "total_exec_time_ms": round(total_time, 3),
        "mean_exec_time_ms": round(total_time / call_count, 3),
        "rows": row_count,
        "rows_per_call": _rounded_ratio(row_count, call_count),
        "shared_blocks_hit": shared_hit_count,
        "shared_blocks_read": shared_read_count,
        "shared_block_cache_hit_ratio": _rounded_ratio(
            shared_hit_count,
            shared_hit_count + shared_read_count,
        ),
        "temp_blocks_read": int(temp_reads),
        "temp_blocks_written": int(temp_writes),
    }


def _collect_tenant(
    tenant: str,
    *,
    options: ReportOptions,
    env: Mapping[str, str],
    connector: TenantConnector,
) -> dict[str, Any]:
    tenant_report: dict[str, Any] = {
        "tenant": tenant,
        "extension_installed": False,
        "collector_preloaded": False,
        "collector_reset_at": None,
        "collector_age_seconds": None,
        "collector_deallocations": None,
        "statements": [],
        "errors": [],
    }
    try:
        with connector(tenant, env) as connection, connection.cursor() as cursor:
            cursor.execute(_EXTENSION_STATUS_SQL)
            status_row = cursor.fetchone()
            if status_row is None:
                raise RuntimeError("extension status query returned no row")
            database_name, extension_installed, extension_in_public, collector_preloaded = status_row
            if database_name != tenant:
                raise RuntimeError("tenant connection resolved to an unexpected database")

            tenant_report["extension_installed"] = bool(extension_installed)
            tenant_report["collector_preloaded"] = bool(collector_preloaded)
            if not extension_installed:
                tenant_report["errors"].append(
                    {"check": "extension", "message": "pg_stat_statements is not installed for this tenant"}
                )
                return tenant_report
            if not extension_in_public:
                tenant_report["errors"].append(
                    {"check": "extension", "message": "pg_stat_statements is not installed in the expected schema"}
                )
                return tenant_report
            if not collector_preloaded:
                tenant_report["errors"].append(
                    {"check": "collector", "message": "pg_stat_statements is not preloaded by the PostgreSQL server"}
                )
                return tenant_report

            cursor.execute(_COLLECTOR_STATUS_SQL)
            collector_row = cursor.fetchone()
            if collector_row is None:
                raise RuntimeError("collector status query returned no row")
            stats_reset, stats_age_seconds, deallocations = collector_row
            age_seconds = max(int(stats_age_seconds), 0)
            tenant_report["collector_reset_at"] = _isoformat_utc(stats_reset)
            tenant_report["collector_age_seconds"] = age_seconds
            tenant_report["collector_deallocations"] = int(deallocations)

            cursor.execute(
                _TOP_STATEMENTS_SQL,
                {"limit": options.limit, "min_calls": options.min_calls},
            )
            tenant_report["statements"] = [
                _statement_metric(row, stats_age_seconds=age_seconds) for row in cursor.fetchall()
            ]
    except Exception as exc:  # noqa: BLE001 - report every selected tenant without leaking secrets
        tenant_report["errors"].append({"check": "collection", "message": _safe_error(exc)})
    return tenant_report


def collect_query_telemetry(
    tenants: Sequence[str],
    *,
    options: ReportOptions | None = None,
    env: Mapping[str, str] | None = None,
    connector: TenantConnector | None = None,
) -> dict[str, Any]:
    """Collect a stable JSON report for an explicit set of tenant databases."""
    tenant_names = dedupe_tenants(normalize_tenant_name(tenant) for tenant in tenants)
    if not tenant_names:
        raise ValueError("At least one tenant is required")
    if len(tenant_names) > MAX_TENANTS:
        raise ValueError(f"At most {MAX_TENANTS} tenants may be reported at once")
    report_options = options or ReportOptions()
    env_map = os.environ if env is None else env
    open_tenant = connector or _default_tenant_connector
    tenant_reports = [
        _collect_tenant(
            tenant,
            options=report_options,
            env=env_map,
            connector=open_tenant,
        )
        for tenant in tenant_names
    ]
    return {
        "report": REPORT_NAME,
        "generated_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "ok": all(not tenant_report["errors"] for tenant_report in tenant_reports),
        "tenant_count": len(tenant_names),
        "selection": {"limit_per_tenant": report_options.limit, "min_calls": report_options.min_calls},
        "privacy": {
            "query_text_included": False,
            "bind_values_included": False,
            "runtime_instrumentation_enabled": False,
        },
        "tenants": tenant_reports,
    }


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--tenant",
        action="append",
        dest="tenants",
        help="Tenant database to report. Repeat for multiple tenants; otherwise use explicit tenant env settings.",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=DEFAULT_LIMIT,
        help=f"Maximum statement fingerprints per tenant (1-{MAX_LIMIT}; default: {DEFAULT_LIMIT}).",
    )
    parser.add_argument(
        "--min-calls",
        type=int,
        default=DEFAULT_MIN_CALLS,
        help=f"Minimum calls in the current statistics window (default: {DEFAULT_MIN_CALLS}).",
    )
    return parser.parse_args(argv)


def _error_report(exc: BaseException) -> dict[str, Any]:
    return {
        "report": REPORT_NAME,
        "generated_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "ok": False,
        "tenant_count": 0,
        "errors": [{"check": "configuration", "message": _safe_error(exc)}],
        "tenants": [],
    }


def main(argv: Sequence[str] | None = None) -> int:
    load_dotenv(dotenv_path=PROJECT_ROOT / ".env")
    try:
        args = parse_args(argv)
        options = ReportOptions(limit=args.limit, min_calls=args.min_calls)
        tenants = resolve_selected_tenants(args.tenants)
        report = collect_query_telemetry(tenants, options=options)
    except Exception as exc:  # noqa: BLE001 - command must fail with redacted structured output
        report = _error_report(exc)
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
