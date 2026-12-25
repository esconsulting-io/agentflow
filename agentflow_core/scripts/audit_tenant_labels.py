"""Read-only inventory of retained tenant labels in each tenant database."""

from __future__ import annotations

import argparse
from collections.abc import Mapping, Sequence
import json
import os

from psycopg import sql

from agentflow_core.scripts.audit_tenant_migration_heads import TenantConnector, connect_readonly_tenant
from agentflow_core.tenant_discovery import resolve_tenants


def audit_tenant_labels(
    tenants: Sequence[str], *, env: Mapping[str, str] | None = None, connector: TenantConnector | None = None
) -> dict:
    reports = []
    connect = connector or connect_readonly_tenant
    for tenant in sorted(set(tenants)):
        try:
            with connect(tenant, os.environ if env is None else env) as connection, connection.cursor() as cursor:
                cursor.execute("SET LOCAL statement_timeout = '30s'")
                cursor.execute(
                    "SELECT table_name, column_name FROM information_schema.columns "
                    "WHERE table_schema='public' AND column_name IN ('tenant','tenant_id','tenant_name') "
                    "AND data_type IN ('text','character varying','character') ORDER BY table_name,column_name"
                )
                columns = cursor.fetchall()
                tables = []
                for table, column in columns:
                    cursor.execute(
                        sql.SQL(
                            "SELECT count(*), count(*) FILTER (WHERE {column} IS NULL), "
                            "count(*) FILTER (WHERE {column} IS NOT NULL AND {column} <> %s) FROM {table}"
                        ).format(column=sql.Identifier(column), table=sql.Identifier("public", table)),
                        (tenant,),
                    )
                    total, unlabeled, mismatched = cursor.fetchone()
                    tables.append(
                        {
                            "table": table,
                            "column": column,
                            "total": total,
                            "unlabeled": unlabeled,
                            "mismatched": mismatched,
                        }
                    )
                state = "clean" if tables else "no_label_columns"
                if any(table["mismatched"] for table in tables):
                    state = "mismatch"
                reports.append({"tenant": tenant, "state": state, "tables": tables})
        except Exception as exc:  # noqa: BLE001 - continue inventory without exposing connection strings or row values
            reports.append({"tenant": tenant, "state": "unavailable", "error_type": type(exc).__name__, "tables": []})
    return {
        "audit": "retained_tenant_labels",
        "ok": bool(reports) and all(r["state"] == "clean" for r in reports),
        "tenants": reports,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tenant", action="append", dest="tenants", help="Exact tenant database to audit, repeatable")
    args = parser.parse_args()
    try:
        report = audit_tenant_labels(args.tenants if args.tenants is not None else resolve_tenants())
    except Exception as exc:  # noqa: BLE001 - discovery failure retains a safe machine-readable result
        report = {"audit": "retained_tenant_labels", "ok": False, "error_type": type(exc).__name__, "tenants": []}
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
