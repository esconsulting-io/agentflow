#!/usr/bin/env python3
"""Report every resolved tenant database's Alembic state without writes."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from contextlib import AbstractContextManager
import json
import os
from typing import Any, Callable, Literal

from agentflow_core.extensions.migrations import MigrationPlan, MigrationTarget, build_migration_plan
from agentflow_core.tenant_discovery import build_tenant_database_url, resolve_tenants

AUDIT_NAME = "tenant_migration_heads"

MigrationState = Literal["current", "behind", "divergent", "unversioned", "unreachable"]
TenantConnector = Callable[[str, Mapping[str, str]], AbstractContextManager[Any]]


def _psycopg_url(value: str) -> str:
    return value.replace("postgresql+asyncpg://", "postgresql://").replace("postgresql+psycopg://", "postgresql://")


def connect_readonly_tenant(tenant: str, env: Mapping[str, str]) -> AbstractContextManager[Any]:
    import psycopg

    return psycopg.connect(
        _psycopg_url(build_tenant_database_url(tenant, env=env)),
        options="-c default_transaction_read_only=on",
    )


def _target_version_relation(target: MigrationTarget) -> str:
    if target.version_table_schema is None:
        return "alembic_version"
    return f'"{target.version_table_schema}"."alembic_version"'


def classify_target_state(target: MigrationTarget, applied_revisions: Sequence[str]) -> MigrationState:
    applied = set(applied_revisions)
    if not applied:
        return "unversioned"
    if applied == {target.head}:
        return "current"
    if applied.issubset(target.known_revisions):
        return "behind"
    return "divergent"


def _tenant_state(target_states: Sequence[MigrationState]) -> MigrationState:
    for state in ("divergent", "unversioned", "behind"):
        if state in target_states:
            return state
    return "current"


def audit_tenant_heads(
    tenants: Sequence[str],
    *,
    env: Mapping[str, str] | None = None,
    connector: TenantConnector | None = None,
    migration_plan: MigrationPlan | None = None,
) -> dict[str, Any]:
    tenant_names = list(dict.fromkeys(tenants))
    plan = migration_plan or build_migration_plan()
    local_heads = [target.head for target in plan.targets]
    report: dict[str, Any] = {
        "audit": AUDIT_NAME,
        "local_heads": local_heads,
        "migration_targets": [
            {"target_id": target.target_id, "head": target.head, "version_table_schema": target.version_table_schema}
            for target in plan.targets
        ],
        "tenant_count": len(tenant_names),
        "ok": False,
        "summary": dict.fromkeys(("current", "behind", "divergent", "unversioned", "unreachable"), 0),
        "tenants": [],
    }
    if not tenant_names:
        report["error"] = "No active tenant databases were resolved"
        return report
    if not plan.targets:
        report["error"] = "The local migration plan has no targets"
        return report

    open_tenant = connector or connect_readonly_tenant
    env_map = os.environ if env is None else env
    for tenant in tenant_names:
        try:
            with open_tenant(tenant, env_map) as connection, connection.cursor() as cursor:
                target_reports = []
                for target in plan.targets:
                    relation = _target_version_relation(target)
                    cursor.execute("SELECT to_regclass(%s)", (relation,))
                    registration = cursor.fetchone()
                    if registration is None or registration[0] is None:
                        applied = []
                    else:
                        cursor.execute(f"SELECT version_num FROM {relation} ORDER BY version_num")
                        applied = sorted({str(row[0]) for row in cursor.fetchall()})
                    target_reports.append(
                        {
                            "target_id": target.target_id,
                            "state": classify_target_state(target, applied),
                            "applied_revisions": applied,
                            "expected_head": target.head,
                        }
                    )
            state = _tenant_state([target_report["state"] for target_report in target_reports])
            tenant_report = {
                "tenant": tenant,
                "state": state,
                "targets": target_reports,
                "error": None,
            }
        except Exception as exc:  # noqa: BLE001 - one tenant must not hide the rest
            tenant_report = {
                "tenant": tenant,
                "state": "unreachable",
                "targets": [],
                "error": f"{type(exc).__name__}: tenant connection or migration read failed",
            }
        report["tenants"].append(tenant_report)
        report["summary"][tenant_report["state"]] += 1
    report["ok"] = report["summary"]["current"] == len(tenant_names)
    return report


def main() -> int:
    try:
        report = audit_tenant_heads(resolve_tenants())
    except Exception as exc:  # noqa: BLE001 - preserve a machine-readable failure
        report = {
            "audit": AUDIT_NAME,
            "local_heads": [],
            "tenant_count": 0,
            "ok": False,
            "summary": {},
            "tenants": [],
            "error": f"{type(exc).__name__}: tenant discovery or migration audit failed",
        }
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
