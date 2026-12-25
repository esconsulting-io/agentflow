#!/usr/bin/env python3
"""Read-only preflight for KB binding UUID canonicalization."""

from __future__ import annotations

import argparse
import json
import os
from typing import Any

from agentflow_core.tenant_discovery import build_tenant_database_url, discover_tenants_from_postgres

_PARTIAL_TENANT_ENV = ("TENANT", "TENANT_NAMES", "TENANT_DATABASES")

_AUDIT_SQL = """
WITH candidates AS (
    SELECT binding.*,
           (
               SELECT exact_kb.id
               FROM knowledge_bases AS exact_kb
               WHERE exact_kb.id::text = binding.resource_id
           ) AS exact_kb_id,
           (
               SELECT count(*)
               FROM knowledge_bases AS name_kb
               WHERE name_kb.name = binding.resource_id
                 AND name_kb.owner_provider = binding.provider
                 AND name_kb.owner_scope_type = binding.scope_type
                 AND name_kb.owner_scope_id = binding.scope_id
           ) AS name_match_count,
           (
               SELECT name_kb.id
               FROM knowledge_bases AS name_kb
               WHERE name_kb.name = binding.resource_id
                 AND name_kb.owner_provider = binding.provider
                 AND name_kb.owner_scope_type = binding.scope_type
                 AND name_kb.owner_scope_id = binding.scope_id
               ORDER BY name_kb.id
               LIMIT 1
           ) AS first_name_kb_id
    FROM scoped_resource_bindings AS binding
    WHERE replace(lower(binding.resource_type), '-', '_') = 'knowledge_base'
), resolved AS (
    SELECT candidates.*,
           CASE
               WHEN exact_kb_id IS NOT NULL THEN exact_kb_id
               WHEN name_match_count = 1 THEN first_name_kb_id
               ELSE NULL
           END AS canonical_kb_id
    FROM candidates
), grouped AS (
    SELECT provider, scope_type, scope_id, canonical_kb_id,
           count(*) AS row_count,
           count(DISTINCT (
               binding_action,
               binding_document,
               inheritance_policy,
               included_external_scope_ids,
               excluded_external_scope_ids
           )) AS policy_variant_count
    FROM resolved
    WHERE canonical_kb_id IS NOT NULL
    GROUP BY provider, scope_type, scope_id, canonical_kb_id
), conflict_items AS (
    SELECT jsonb_build_object(
               'reason', 'ambiguous_name',
               'binding_id', id,
               'provider', provider,
               'scope_type', scope_type,
               'scope_id', scope_id,
               'name_match_count', name_match_count
           ) AS item
    FROM resolved
    WHERE exact_kb_id IS NULL AND name_match_count > 1
    UNION ALL
    SELECT jsonb_build_object(
               'reason', 'conflicting_policy',
               'provider', provider,
               'scope_type', scope_type,
               'scope_id', scope_id,
               'canonical_kb_id', canonical_kb_id,
               'row_count', row_count,
               'policy_variant_count', policy_variant_count
           ) AS item
    FROM grouped
    WHERE policy_variant_count > 1
    UNION ALL
    SELECT jsonb_build_object(
               'reason', 'unresolved_deny',
               'binding_id', id,
               'provider', provider,
               'scope_type', scope_type,
               'scope_id', scope_id,
               'resource_id', resource_id,
               'binding_action', binding_action
           ) AS item
    FROM resolved
    WHERE canonical_kb_id IS NULL
      AND name_match_count = 0
      AND binding_action <> 'add'
), orphan_items AS (
    SELECT jsonb_build_object(
               'binding_id', id,
               'provider', provider,
               'scope_type', scope_type,
               'scope_id', scope_id,
               'resource_id', resource_id,
               'binding_action', binding_action
           ) AS item
    FROM resolved
    WHERE canonical_kb_id IS NULL AND name_match_count = 0
)
SELECT
    (
        SELECT count(*) FROM resolved
        WHERE canonical_kb_id IS NULL AND name_match_count = 0
    ) AS orphan_count,
    coalesce((SELECT jsonb_agg(item) FROM orphan_items), '[]'::jsonb) AS orphan_bindings,
    coalesce((SELECT jsonb_agg(item) FROM conflict_items), '[]'::jsonb) AS conflicts,
    (
        SELECT coalesce(sum(row_count - 1) FILTER (WHERE policy_variant_count = 1), 0)
        FROM grouped
    ) AS mergeable_duplicate_count
"""


def _psycopg_url(value: str) -> str:
    return value.replace("postgresql+asyncpg://", "postgresql://").replace("postgresql+psycopg://", "postgresql://")


def audit_tenant(tenant: str, *, env: dict[str, str]) -> dict[str, Any]:
    import psycopg
    from psycopg.rows import dict_row

    with (
        psycopg.connect(
            _psycopg_url(build_tenant_database_url(tenant, env=env)),
            options="-c default_transaction_read_only=on",
            row_factory=dict_row,
        ) as connection,
        connection.cursor() as cursor,
    ):
        cursor.execute(_AUDIT_SQL)
        row = dict(cursor.fetchone())
    conflicts = list(row["conflicts"] or [])
    return {
        "tenant": tenant,
        "ready": not conflicts,
        "orphan_count": int(row["orphan_count"] or 0),
        "orphan_bindings": list(row["orphan_bindings"] or []),
        "mergeable_duplicate_count": int(row["mergeable_duplicate_count"] or 0),
        "conflicts": conflicts,
    }


def resolve_tenants_for_audit(*, explicit_tenants: list[str] | None, env: dict[str, str]) -> tuple[list[str], str]:
    if explicit_tenants:
        return list(dict.fromkeys(explicit_tenants)), "explicit"
    narrowed_by = [name for name in _PARTIAL_TENANT_ENV if env.get(name, "").strip()]
    if narrowed_by:
        raise ValueError(
            f"Unset {', '.join(narrowed_by)} before a fleet audit, or pass --tenant to make partial coverage explicit"
        )
    return discover_tenants_from_postgres(env), "postgresql_discovery"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tenant", action="append", dest="tenants", help="Tenant to audit (repeatable)")
    args = parser.parse_args()
    env = dict(os.environ)
    try:
        tenants, coverage = resolve_tenants_for_audit(explicit_tenants=args.tenants, env=env)
    except ValueError as error:
        parser.error(str(error))
    if not tenants:
        parser.error("No active tenant databases were resolved")
    results = [audit_tenant(tenant, env=env) for tenant in tenants]
    print(
        json.dumps(
            {"ready": all(row["ready"] for row in results), "coverage": coverage, "tenants": results},
            indent=2,
            sort_keys=True,
        )
    )
    return 0 if all(row["ready"] for row in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
