#!/usr/bin/env python3
"""Count, per tenant, the stored ``reasoning_effort`` rows that migration 0342 rewrites, rejects, or leaves.

Read-only: each tenant connection runs with ``default_transaction_read_only = on`` and executes only SELECTs.
Every row is classified with the migration's own rewrite, so ``rewrite`` counts the rows the migration would
change per target and ``blocking`` lists each row that would stop it (a ``reasoning_effort`` value beside a
``reasoning`` value, or an unsupported effort), with its table, row id and JSON path. ``left_unchanged`` counts the
legacy-key rows the migration keeps: Agent Lab recommendation proposals, evaluation run configuration snapshots
(whose fingerprints change for every agent in ``agent_llm_config``), chat-configuration system events and
execution metrics.

Tenants resolve from ``TENANT``, then ``TENANT_NAMES``/``TENANT_DATABASES``, then database discovery. Run from the
repository root::

    TENANT=<tenant> PYTHONPATH=. python scripts/reasoning_effort_inventory.py

The JSON report goes to stdout. The exit status is 1 when a tenant cannot be read or holds a blocking row.
"""

from __future__ import annotations

from collections.abc import Sequence
import importlib
import json
from typing import Any

import psycopg

from agentflow_core.tenant_discovery import build_tenant_database_url, resolve_tenants

MIGRATION = "0342_reasoning_config_canonical"
_migration = importlib.import_module(f"agentflow_core.migrations.versions.{MIGRATION}")

REWRITE_TARGETS = (
    "agent_llm_config",
    "agent_lab_candidates",
    "agent_lab_source_seed",
    "agent_lab_evaluation_source",
    "agent_lab_message_responses",
    "agent_lab_recommendation_evidence",
)
_LEFT_UNCHANGED = {
    "agent_lab_recommendation_proposals": """
        SELECT count(*) FROM conversations
        WHERE jsonb_path_exists(
            extra_metadata #> '{agent_lab,auto,proposals}', '$[*].proposal.changes[*].path ? (@ == "reasoning_effort")'
        )
        OR jsonb_path_exists(
            extra_metadata #> '{agent_lab,auto,proposals}',
            '$[*].proposal.effective_config.runtime_overrides.reasoning_effort'
        )
    """,
    "evaluation_run_configurations": """
        SELECT count(*) FROM evaluation_runs WHERE agent_configuration::text LIKE '%"reasoning_effort"%'
    """,
    "chat_configuration_events": """
        SELECT count(*) FROM conversation_parts WHERE extra_metadata ? 'chat_change_reasoning_effort_from'
    """,
    "execution_metrics": """
        SELECT count(*) FROM execution_metrics WHERE custom_metrics::text LIKE '%primary_reasoning_effort%'
    """,
}
_AGENT_VALUES = """
    SELECT llm_config::jsonb->>'reasoning_effort' AS value, is_system_agent, count(*)
    FROM agents
    WHERE llm_config::jsonb ? 'reasoning_effort'
    GROUP BY 1, 2
    ORDER BY 1, 2
"""


def _psycopg_url(url: str) -> str:
    return url.replace("postgresql+asyncpg://", "postgresql://").replace("postgresql+psycopg://", "postgresql://")


def connect_read_only(tenant: str) -> psycopg.Connection:
    return psycopg.connect(
        _psycopg_url(build_tenant_database_url(tenant)), options="-c default_transaction_read_only=on"
    )


def inventory(connection: psycopg.Connection) -> dict[str, Any]:
    """Classify one tenant database's rows; reads only."""
    rewrite = dict.fromkeys(REWRITE_TARGETS, 0)
    blocking: list[str] = []
    with connection.cursor() as cursor:
        cursor.execute("SELECT version_num FROM alembic_version ORDER BY version_num")
        revisions = [row[0] for row in cursor.fetchall()]
        for target in _migration.TARGETS:
            cursor.execute(f"SELECT id, {target.column}::text FROM {target.table} WHERE {target.condition} ORDER BY id")
            for row_id, value in cursor.fetchall():
                try:
                    document = _migration.decode(target, row_id, value)
                    changed = target.rewrite(document, _migration.location(target, row_id))
                except RuntimeError as exc:
                    blocking.append(str(exc))
                    continue
                for name in changed:
                    rewrite[name] += 1
        cursor.execute(_AGENT_VALUES)
        agent_values = [
            {"reasoning_effort": value, "is_system_agent": is_system_agent, "count": count}
            for value, is_system_agent, count in cursor.fetchall()
        ]
        left_unchanged = {}
        for name, statement in _LEFT_UNCHANGED.items():
            cursor.execute(statement)
            left_unchanged[name] = cursor.fetchone()[0]
    return {
        "alembic_revisions": revisions,
        "rewrite": rewrite,
        "agent_llm_config_values": agent_values,
        "blocking": blocking,
        "left_unchanged": left_unchanged,
    }


def inventory_tenants(tenants: Sequence[str]) -> dict[str, Any]:
    report: dict[str, Any] = {"migration": MIGRATION, "ok": True, "tenants": {}}
    for tenant in tenants:
        try:
            with connect_read_only(tenant) as connection:
                tenant_report = inventory(connection)
        except psycopg.Error as exc:
            report["tenants"][tenant] = {"error": f"{type(exc).__name__}: {exc}"}
            report["ok"] = False
            continue
        report["tenants"][tenant] = tenant_report
        if tenant_report["blocking"]:
            report["ok"] = False
    return report


def main() -> int:
    report = inventory_tenants(resolve_tenants())
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
