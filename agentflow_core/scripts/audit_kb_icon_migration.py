#!/usr/bin/env python3
"""Audit tenant migration coverage and persisted KB icon values without writes."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from contextlib import AbstractContextManager
import json
import os
from typing import Any, Callable

from alembic.script import ScriptDirectory
from alembic.script.revision import ResolutionError

from agentflow_core._migration_imports import migration_imports
from agentflow_core.core_paths import MIGRATIONS_ROOT
from agentflow_core.knowledge.icon_contract import KB_UI_ICON_KEYS
from agentflow_core.security.redaction import redact_text
from agentflow_core.tenant_discovery import build_tenant_database_url, resolve_tenants

REQUIRED_MIGRATION = "0128_canonical_ui_icon_keys"
AUDIT_NAME = "kb_icon_migration"

_READ_VERSION_SQL = "SELECT version_num FROM alembic_version ORDER BY version_num"
_READ_KB_ICONS_SQL = """
SELECT id::text, name, (config->'icon')::text, jsonb_typeof(config->'icon')
FROM knowledge_bases
WHERE config ? 'icon'
ORDER BY id
"""

TenantConnector = Callable[[str, Mapping[str, str]], AbstractContextManager[Any]]


def _script_directory() -> ScriptDirectory:
    return ScriptDirectory(str(MIGRATIONS_ROOT))


@migration_imports()
def _revision_lineage_contains(script: ScriptDirectory, current: str, required: str) -> bool:
    """Return whether an applied revision descends from the required revision.

    Alembic stores each revision's parent edge in ``down_revision``. A merge
    revision stores multiple parents there, so following every ``down_revision``
    edge walks the complete ancestor DAG without needing to inspect children.
    """
    pending = [current]
    visited: set[str] = set()
    while pending:
        revision_name = pending.pop()
        if revision_name in visited:
            continue
        visited.add(revision_name)
        try:
            revision = script.get_revision(revision_name)
        except ResolutionError:
            return False
        if revision is None:
            return False
        if revision.revision == required:
            return True
        down_revision = revision.down_revision
        if isinstance(down_revision, str):
            pending.append(down_revision)
        elif down_revision:
            pending.extend(down_revision)
    return False


def _default_tenant_connector(tenant: str, env: Mapping[str, str]) -> AbstractContextManager[Any]:
    """Open a tenant connection whose transactions are read-only at the server."""
    import psycopg

    database_url = build_tenant_database_url(tenant, env=env)
    return psycopg.connect(database_url, options="-c default_transaction_read_only=on")


def _fetch_rows(
    tenant: str,
    statement: str,
    env: Mapping[str, str],
    connector: TenantConnector,
) -> tuple[list[Any], str | None]:
    """Run one SELECT on one tenant and return rows or a safe error description."""
    try:
        with connector(tenant, env) as connection, connection.cursor() as cursor:
            cursor.execute(statement)
            return list(cursor.fetchall()), None
    except Exception as exc:  # noqa: BLE001 - the audit must report every tenant failure
        return [], redact_text(f"{type(exc).__name__}: {exc}")


def _parse_jsonb_text(raw_value: Any) -> Any:
    if raw_value is None or not isinstance(raw_value, str):
        return raw_value
    try:
        return json.loads(raw_value)
    except json.JSONDecodeError:
        return raw_value


def _is_supported_persisted_icon(value: Any) -> bool:
    return value is None or (isinstance(value, str) and value in KB_UI_ICON_KEYS)


def _audit_tenant(
    tenant: str,
    *,
    env: Mapping[str, str],
    connector: TenantConnector,
    script: ScriptDirectory,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    tenant_report: dict[str, Any] = {
        "tenant": tenant,
        "applied_revisions": [],
        "migration_0128_covered": None,
        "unsupported_icons": [],
        "errors": [],
    }
    issues: list[dict[str, Any]] = []

    version_rows, version_error = _fetch_rows(tenant, _READ_VERSION_SQL, env, connector)
    if version_error is not None:
        issue = {"tenant": tenant, "check": "migration", "message": version_error}
        tenant_report["errors"].append(issue)
        issues.append(issue)
    else:
        applied_revisions = sorted({str(row[0]) for row in version_rows})
        migration_covered = bool(applied_revisions) and any(
            _revision_lineage_contains(script, revision, REQUIRED_MIGRATION) for revision in applied_revisions
        )
        tenant_report["applied_revisions"] = applied_revisions
        tenant_report["migration_0128_covered"] = migration_covered
        if not migration_covered:
            issue = {
                "tenant": tenant,
                "check": "migration",
                "message": (
                    f"{REQUIRED_MIGRATION} is not covered by the applied Alembic revisions: {applied_revisions!r}"
                ),
            }
            tenant_report["errors"].append(issue)
            issues.append(issue)

    icon_rows, icon_error = _fetch_rows(tenant, _READ_KB_ICONS_SQL, env, connector)
    if icon_error is not None:
        issue = {"tenant": tenant, "check": "kb_icon_values", "message": icon_error}
        tenant_report["errors"].append(issue)
        issues.append(issue)
    else:
        for row in icon_rows:
            kb_id, name, raw_icon, icon_type = row
            value = _parse_jsonb_text(raw_icon)
            if _is_supported_persisted_icon(value):
                continue
            unsupported = {
                "knowledge_base_id": str(kb_id),
                "name": name,
                "value": value,
                "value_type": icon_type,
            }
            tenant_report["unsupported_icons"].append(unsupported)
            issues.append(
                {
                    "tenant": tenant,
                    "check": "kb_icon_values",
                    "message": "Unsupported persisted knowledge_bases.config.icon value",
                    **unsupported,
                }
            )

    return tenant_report, issues


def audit_tenants(
    tenants: Sequence[str],
    *,
    env: Mapping[str, str] | None = None,
    connector: TenantConnector | None = None,
    script: ScriptDirectory | None = None,
) -> dict[str, Any]:
    """Audit every resolved tenant and return the stable JSON report object."""
    env_map = os.environ if env is None else env
    tenant_names = list(tenants)
    report: dict[str, Any] = {
        "audit": AUDIT_NAME,
        "required_migration": REQUIRED_MIGRATION,
        "tenant_count": len(tenant_names),
        "ok": False,
        "issues": [],
        "tenants": [],
    }
    if not tenant_names:
        report["issues"] = [{"check": "tenant_discovery", "message": "No active tenant databases were resolved"}]
        return report

    migration_script = script or _script_directory()
    with migration_imports():
        required = migration_script.get_revision(REQUIRED_MIGRATION)
    if required is None:
        report["issues"] = [
            {
                "check": "audit_configuration",
                "message": (
                    f"Required migration {REQUIRED_MIGRATION} is missing from the local Alembic script directory"
                ),
            }
        ]
        return report

    open_tenant = connector or _default_tenant_connector
    for tenant in tenant_names:
        tenant_report, issues = _audit_tenant(
            tenant,
            env=env_map,
            connector=open_tenant,
            script=migration_script,
        )
        report["tenants"].append(tenant_report)
        report["issues"].extend(issues)

    report["ok"] = not report["issues"]
    return report


def _error_report(message: str) -> dict[str, Any]:
    return {
        "audit": AUDIT_NAME,
        "required_migration": REQUIRED_MIGRATION,
        "tenant_count": 0,
        "ok": False,
        "issues": [{"check": "tenant_discovery", "message": message}],
        "tenants": [],
    }


def main() -> int:
    try:
        tenants = resolve_tenants()
        report = audit_tenants(tenants)
    except Exception as exc:  # noqa: BLE001 - command must fail loudly with a report
        report = _error_report(redact_text(f"{type(exc).__name__}: {exc}"))
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
