"""CHECK the closed vocabularies that code used to normalise or trust (CQ-035, rulebook DATA-1).

Adds ``<column> IN (...)`` CHECKs for batch_jobs/batch_job_items/scheduled_job_executions ``status``, the usage
``principal_type`` columns, ``scoped_resource_bindings.resource_type``, ``admin_audit_events.actor_principal_type``,
``budget_monthly_balances.counter_kind``, ``catalog_origin_receipts.resource_kind``, ``connections.owner_kind``,
``execution_metrics.execution_type``, ``funder_delivery_events.transition_phase`` and
``icon_asset_references.resource_type``. The value lists are frozen here; the application reads the same lists from
``framework/database/closed_vocabularies.py``.

Data change: ``scoped_resource_bindings.resource_type`` is rewritten once to canonical snake_case
(``btrim``/``lower``/``-`` to ``_``), so readers no longer normalise at read time. A row whose canonical spelling
collides with an existing binding is collapsed only when both carry the same policy; conflicting policy aborts the
migration rather than guess. Runtime snapshots for every scope whose bindings were rewritten are revoked, as 0249
did, so no pre-migration token outlives the canonical policy.

Each CHECK is added NOT VALID (brief ACCESS EXCLUSIVE lock), then validated in autocommit under SHARE UPDATE
EXCLUSIVE. A CHECK is validated only when no existing row breaks it: these columns accepted any string before, so a
tenant holding a historical value keeps it (new writes are still checked) and the migration emits a WARNING naming
the constraint and count instead of failing the deploy. Timeouts come from migrations/env.py.
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0465_closed_vocabulary_checks"
down_revision = "0477_outbox_claim_state"
branch_labels = None
depends_on = None
backward_compatible = True


def _values(*values: str) -> str:
    return ", ".join(f"'{value}'" for value in values)


_USAGE_PRINCIPAL_TYPES = _values("human", "service", "system")
_RESOURCE_TYPES = _values(
    "tool",
    "mcp_server",
    "integration",
    "guardrail",
    "agent",
    "sub_agent",
    "knowledge_base",
    "artifact_type",
    "skill",
    "managed_file",
    "branding",
    "memory_policy",
)
# (table, constraint, expression)
_CHECKS = (
    (
        "batch_jobs",
        "ck_batch_jobs_status",
        "status IN ("
        + _values("queued", "processing", "submitted", "submission_unknown", "completed", "failed", "cancelled")
        + ")",
    ),
    (
        "batch_job_items",
        "ck_batch_job_items_status",
        "status IN (" + _values("pending", "processing", "completed", "failed", "cancelled") + ")",
    ),
    (
        "scheduled_job_executions",
        "ck_scheduled_job_executions_status",
        "status IN (" + _values("queued", "running", "completed", "failed") + ")",
    ),
    ("llm_usage_events", "ck_llm_usage_events_principal_type", f"principal_type IN ({_USAGE_PRINCIPAL_TYPES})"),
    ("tenant_month_spend", "ck_tenant_month_spend_principal_type", f"principal_type IN ({_USAGE_PRINCIPAL_TYPES})"),
    (
        "usage_summary_daily",
        "ck_usage_summary_daily_principal_type",
        f"principal_type IS NULL OR principal_type IN ({_USAGE_PRINCIPAL_TYPES})",
    ),
    (
        "usage_summary_hourly",
        "ck_usage_summary_hourly_principal_type",
        f"principal_type IS NULL OR principal_type IN ({_USAGE_PRINCIPAL_TYPES})",
    ),
    (
        "scoped_resource_bindings",
        "ck_scoped_resource_bindings_resource_type",
        f"resource_type IN ({_RESOURCE_TYPES})",
    ),
    (
        "admin_audit_events",
        "ck_admin_audit_events_actor_principal_type",
        "actor_principal_type IN (" + _values("user", "machine", "service", "admin") + ")",
    ),
    (
        "budget_monthly_balances",
        "ck_budget_monthly_balances_counter_kind",
        "counter_kind IN ("
        + _values(
            "team",
            "requested_model",
            "resolved_model",
            "model_family",
            "provider",
            "operation",
            "service_tier",
            "agent",
        )
        + ")",
    ),
    (
        "catalog_origin_receipts",
        "ck_catalog_origin_receipts_resource_kind",
        "resource_kind IN ("
        + _values(
            "agent", "artifact_type", "guardrail", "knowledge_base", "mcp_server", "prompt_block", "skill", "tool"
        )
        + ")",
    ),
    ("connections", "ck_connections_owner_kind", "owner_kind IN (" + _values("user", "workspace") + ")"),
    (
        "execution_metrics",
        "ck_execution_metrics_execution_type",
        "execution_type IN (" + _values("agent", "sub_agent", "tool", "sub_tool") + ")",
    ),
    (
        "funder_delivery_events",
        "ck_funder_delivery_events_transition_phase",
        "transition_phase IS NULL OR transition_phase IN (" + _values("settled", "rejected") + ")",
    ),
    (
        "icon_asset_references",
        "ck_icon_asset_references_resource_type",
        "resource_type IN ("
        + _values(
            "agents",
            "tools",
            "knowledge_bases",
            "artifacts",
            "mention_types",
            "mcp_servers",
            "agent_definition_versions",
            "tool_definition_versions",
            "conversation_parts",
        )
        + ")",
    ),
)
_CANONICAL = "replace(lower(btrim(binding.resource_type)), '-', '_')"


def _canonicalise_resource_types() -> None:
    op.execute(
        f"""
        DO $$
        BEGIN
            IF EXISTS (
                SELECT 1
                FROM scoped_resource_bindings AS binding
                GROUP BY binding.provider, binding.scope_type, binding.scope_id, {_CANONICAL}, binding.resource_id
                HAVING count(*) > 1
                   AND count(DISTINCT (
                       binding.binding_action,
                       binding.binding_document,
                       binding.inheritance_policy,
                       binding.included_external_scope_ids,
                       binding.excluded_external_scope_ids
                   )) > 1
            ) THEN
                RAISE EXCEPTION 'scoped resource bindings conflict after resource_type canonicalisation';
            END IF;
        END
        $$;
        """
    )
    op.execute(
        f"""
        WITH affected_scopes AS (
            SELECT DISTINCT binding.provider, binding.scope_type, binding.scope_id
            FROM scoped_resource_bindings AS binding
            WHERE binding.resource_type <> {_CANONICAL}
        )
        UPDATE runtime_session_snapshots AS snapshot
        SET revoked_at = now()
        WHERE snapshot.revoked_at IS NULL
          AND EXISTS (
              SELECT 1
              FROM runtime_session_scope_members AS member
              JOIN affected_scopes AS affected
                ON affected.provider = member.provider
               AND affected.scope_type = member.scope_type
               AND affected.scope_id = member.scope_id
              WHERE member.snapshot_id = snapshot.id
          )
        """
    )
    # Identical duplicates collapse to the canonical row, or the earliest one when none is canonical yet.
    op.execute(
        f"""
        WITH ranked AS (
            SELECT binding.id,
                   row_number() OVER (
                       PARTITION BY binding.provider, binding.scope_type, binding.scope_id, {_CANONICAL},
                                    binding.resource_id
                       ORDER BY (binding.resource_type = {_CANONICAL}) DESC, binding.created_at, binding.id
                   ) AS canonical_rank
            FROM scoped_resource_bindings AS binding
        )
        DELETE FROM scoped_resource_bindings AS binding
        USING ranked
        WHERE binding.id = ranked.id
          AND ranked.canonical_rank > 1
        """
    )
    op.execute(
        f"""
        UPDATE scoped_resource_bindings AS binding
        SET resource_type = {_CANONICAL}, updated_at = now()
        WHERE binding.resource_type <> {_CANONICAL}
        """
    )


def upgrade() -> None:
    connection = op.get_bind()
    _canonicalise_resource_types()
    for table, constraint, expression in _CHECKS:
        op.execute(f"ALTER TABLE {table} DROP CONSTRAINT IF EXISTS {constraint}")
        op.execute(f"ALTER TABLE {table} ADD CONSTRAINT {constraint} CHECK ({expression}) NOT VALID")

    # Leaving the transaction commits the short ACCESS EXCLUSIVE DDL above; each validation then scans under
    # SHARE UPDATE EXCLUSIVE, so writers keep going during the historical scan. Re-running is safe.
    with op.get_context().autocommit_block():
        for table, constraint, expression in _CHECKS:
            breaking = connection.scalar(sa.text(f"SELECT count(*) FROM {table} WHERE NOT ({expression})"))
            if breaking:
                op.execute(
                    f"DO $$ BEGIN RAISE WARNING '{constraint} left NOT VALID: {int(breaking)} existing row(s) "
                    "hold a value outside the vocabulary'; END $$;"
                )
            else:
                op.execute(f"ALTER TABLE {table} VALIDATE CONSTRAINT {constraint}")


def downgrade() -> None:
    # The canonical resource_type spelling is valid for the previous release too; it is not reversed.
    for table, constraint, _expression in _CHECKS:
        op.execute(f"ALTER TABLE {table} DROP CONSTRAINT IF EXISTS {constraint}")
