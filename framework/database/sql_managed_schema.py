"""Physical metadata for SQL-managed tenant tables and retained migration evidence.

Historical migrations own their triggers, privileges, sequence ownership and backfills.

``RETIRED_TABLES`` are still created by historical migrations but nothing reads or writes them: they keep physical
metadata here only so schema-drift checks match the database until their DROP migration lands. They have no ORM
class. ``RETAINED_EVIDENCE_TABLES`` are archives nothing reads that are kept as financial evidence and never dropped.
``UNREFERENCED_TABLE_ALLOWLIST`` names the live tables that no application code names because database
triggers maintain them. Each value is ``"<case>: <reason>"`` with a waiver case that DATA-6/unreferenced-table
(``rules/data_6_unreferenced_table.py``) declares.
"""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from framework.database.closed_vocabularies import (
    BUDGET_COUNTER_KIND_VALUES,
    CATALOG_ORIGIN_RESOURCE_KIND_VALUES,
    FUNDER_DELIVERY_TRANSITION_PHASE_VALUES,
    in_check,
)

# Retired: the 0195 budget schema (dormant since 0199) and one-time migration evidence (0158, 0212, 0231, 0252) that
# nothing reads.
# DROP migration: follows the first stable release that no longer reads budget_monthly_balances (CQ-011).
RETIRED_TABLES: dict[str, str] = {
    "budget_capacity_grants": "retired: dormant 0195 provider-extensible budget schema; no reader or writer",
    "budget_counter_events": "retired: dormant 0195 provider-extensible budget schema; no reader or writer",
    "budget_dimension_set_members": "retired: dormant 0195 provider-extensible budget schema; no reader or writer",
    "budget_dimension_sets": "retired: dormant 0195 provider-extensible budget schema; no reader or writer",
    "budget_legacy_capture": "retired: one-time capture written by migration 0195; no reader",
    "budget_monthly_balances": "retired: dormant 0195 balances; read_budget_status now reads the funder authority",
    "budget_operation_counters": "retired: dormant 0195 provider-extensible budget schema; no reader or writer",
    "budget_operations": "retired: dormant 0195 provider-extensible budget schema; no reader or writer",
    "budget_projection_cursors": "retired: dormant 0195 provider-extensible budget schema; no reader or writer",
    "budget_redis_state": "retired: singleton seeded by migration 0195; no reader or writer",
    "budget_reporting_lineage_members": "retired: child of budget_reporting_lineages; no reader or writer",
    "budget_reporting_lineages": "retired: single legacy lineage seeded by migration 0212; no reader",
    "budget_schema_state": "retired: singleton seeded by migration 0195; no reader or writer",
    "budget_subjects": "retired: subjects seeded by migration 0212; no reader or writer",
    "guardrail_assignment_runtime_backfill": "retired: 0158 downgrade-only marker; no reader or writer",
    "guardrail_runtime_catalog_backfill": "retired: 0158 downgrade-only marker; no reader or writer",
    "legacy_attempt_cutoff": "retired: 0231 cutoff, folded into budget_opening_attempts by 0388; no reader",
    "system_catalog_state": "retired: 0252 singleton; no reader or writer",
    "usage_daily_rollups": "retired: dormant 0195 rollups, superseded by usage_summary_*; no reader or writer",
    "usage_rollup_events": "retired: dormant 0195 rollup ledger, superseded by usage_summary_*; no reader or writer",
}

# Kept on purpose although nothing reads them: archives of financial evidence. Never dropped.
RETAINED_EVIDENCE_TABLES: dict[str, str] = {
    "legacy_estimate_conflict_archive": "retained-evidence: retained financial evidence (decision 2026-12-08)",
    "legacy_usage_outbox_archive": "retained-evidence: retained financial evidence (decision 2026-12-08)",
    "rejected_admission_usage_archive": "retained-evidence: retained financial evidence (decision 2026-12-08)",
}

# Live tables no application code names: database triggers maintain them.
UNREFERENCED_TABLE_ALLOWLIST: dict[str, str] = {
    "budget_cutover_rebuild_receipts": "trigger-maintained: 0388 cutover evidence; financial_cohort_immutable guard",
    "budget_opening_attempts": "trigger-maintained: 0388 financial cohort; financial_cohort_immutable guards it",
    "budget_opening_receipts": "trigger-maintained: 0388 financial cohort; financial_cohort_immutable guards it",
    "icon_asset_references": "trigger-maintained: sync_icon_asset_references (0448) on every icon-bearing table",
}


def declare_sql_managed_tables(metadata: sa.MetaData) -> None:
    """Declare every SQL-managed table on ``metadata``, in a fixed order."""
    _declare_budget_and_catalog_tables(metadata)
    _declare_funder_authority_tables(metadata)
    _declare_funder_event_tables(metadata)
    _declare_funder_policy_tables(metadata)
    _declare_backfill_and_exposure_tables(metadata)
    _declare_retained_evidence_tables(metadata)
    _declare_retired_budget_identity_tables(metadata)
    _declare_retired_budget_balance_tables(metadata)
    _declare_retired_budget_operation_tables(metadata)
    _declare_retired_budget_counter_tables(metadata)
    _declare_retired_usage_archives(metadata)


def _declare_budget_and_catalog_tables(metadata: sa.MetaData) -> None:
    """Budget audit, funding provider and catalog origin receipts."""
    sa.Table(
        "budget_change_audit",
        metadata,
        sa.Column("id", sa.BigInteger, sa.Identity(always=True), primary_key=True),
        sa.Column("tenant_name", sa.Text, nullable=False),
        sa.Column("resource_type", sa.Text, nullable=False, info={"open_vocabulary": True}),
        sa.Column("resource_id", sa.Text, nullable=False),
        sa.Column("actor_id", sa.Text, nullable=False),
        sa.Column("request_id", sa.Text, nullable=False),
        sa.Column("reason", sa.Text, nullable=False),
        sa.Column("old_value", postgresql.JSONB, nullable=False),
        sa.Column("new_value", postgresql.JSONB, nullable=False),
        sa.Column(
            "effective_from", sa.DateTime(timezone=True), server_default=sa.text("clock_timestamp()"), nullable=False
        ),
        sa.CheckConstraint(
            "jsonb_typeof(new_value) = ANY (ARRAY['object'::text, 'null'::text])",
            name="budget_change_audit_new_value_check",
        ),
        sa.CheckConstraint(
            "jsonb_typeof(old_value) = ANY (ARRAY['object'::text, 'null'::text])",
            name="budget_change_audit_old_value_check",
        ),
        sa.Index("ix_budget_change_audit_resource", "resource_type", "resource_id", sa.column("id").desc()),
    )
    sa.Table(
        "budget_funding_provider",
        metadata,
        sa.Column("tenant_name", sa.Text, primary_key=True),
        sa.Column("provider", sa.Text, nullable=False),
        sa.Column("recorded_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint("provider <> ''::text", name="budget_funding_provider_provider_check"),
        sa.CheckConstraint("tenant_name <> ''::text", name="budget_funding_provider_tenant_name_check"),
    )
    sa.Table(
        "catalog_origin_receipts",
        metadata,
        sa.Column("id", sa.BigInteger, sa.Identity(always=True), primary_key=True),
        sa.Column(
            "resource_kind",
            sa.String(32),
            sa.CheckConstraint(
                in_check("resource_kind", CATALOG_ORIGIN_RESOURCE_KIND_VALUES),
                name="ck_catalog_origin_receipts_resource_kind",
            ),
            nullable=False,
        ),
        sa.Column("resource_id", sa.String(255), nullable=False),
        sa.Column("surface", sa.String(32), nullable=False),
        sa.Column(
            "conversation_id",
            sa.String(255),
            info={
                "fk_exempt": "evidence: append-only catalog creation receipt; kept after the conversation is deleted"
            },
        ),
        sa.Column("draft_artifact_id", sa.String(36)),
        sa.Column("source_part_id", sa.String(255)),
        sa.Column("source_call_id", sa.String(255)),
        sa.Column("model_name", sa.Text),
        sa.Column("model_evidence", sa.String(32), nullable=False),
        sa.Column("definition_sha256", sa.String(64), nullable=False),
        sa.Column(
            "recorded_at", sa.DateTime(timezone=True), server_default=sa.text("clock_timestamp()"), nullable=False
        ),
        sa.CheckConstraint(
            "surface::text = 'catalog_api'::text AND conversation_id IS NULL AND draft_artifact_id IS NULL OR "
            "surface::text = 'chat_draft'::text AND conversation_id IS NOT NULL AND draft_artifact_id IS NOT "
            "NULL",
            name="catalog_origin_receipts_check",
        ),
        sa.CheckConstraint(
            "(model_evidence::text = 'single_source_call_model'::text) = (model_name IS NOT NULL)",
            name="catalog_origin_receipts_check1",
        ),
        sa.CheckConstraint(
            "definition_sha256::text ~ '^[0-9a-f]{64}$'::text", name="catalog_origin_receipts_definition_sha256_check"
        ),
        sa.CheckConstraint(
            "model_evidence::text = ANY (ARRAY['unrecorded'::character varying, "
            "'single_source_call_model'::character varying, 'multiple_source_call_models'::character "
            "varying]::text[])",
            name="catalog_origin_receipts_model_evidence_check",
        ),
        sa.CheckConstraint(
            "surface::text = ANY (ARRAY['catalog_api'::character varying, 'chat_draft'::character varying]::text[])",
            name="catalog_origin_receipts_surface_check",
        ),
        sa.Index("catalog_origin_receipts_resource", "resource_kind", "resource_id", sa.column("id").desc()),
    )


def _declare_funder_authority_tables(metadata: sa.MetaData) -> None:
    """Funder attempt bindings and authorities."""
    sa.Table(
        "funder_attempt_bindings",
        metadata,
        sa.Column("attempt_id", postgresql.UUID, primary_key=True),
        sa.Column(
            "enrollment_order",
            sa.BigInteger,
            server_default=sa.text("nextval('funder_attempt_bindings_enrollment_order_seq'::regclass)"),
            nullable=False,
        ),
        sa.Column("subject_key", sa.Text, nullable=False),
        sa.Column("period_start", sa.Date, nullable=False),
        sa.Column("generation", postgresql.UUID, nullable=False),
        sa.Column("evidence_digest", sa.Text, nullable=False),
        sa.Column("ceiling_usd", sa.Numeric, nullable=False),
        sa.Column("recovery_evidence", postgresql.JSONB),
        sa.ForeignKeyConstraint(["attempt_id"], ["provider_attempt_evidence.attempt_id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(
            ["subject_key", "period_start"],
            ["funder_authorities.subject_key", "funder_authorities.period_start"],
            ondelete="RESTRICT",
        ),
        sa.UniqueConstraint("enrollment_order", name="funder_attempt_bindings_enrollment_order_key"),
        sa.CheckConstraint(
            "ceiling_usd >= 0::numeric AND ceiling_usd <= 90071992.54740991 AND ceiling_usd = trunc(ceiling_usd, 8)",
            name="funder_attempt_bindings_ceiling_usd_check",
        ),
        sa.CheckConstraint(
            "evidence_digest ~ '^[0-9a-f]{64}$'::text", name="funder_attempt_bindings_evidence_digest_check"
        ),
        sa.CheckConstraint(
            "recovery_evidence IS NULL OR jsonb_typeof(recovery_evidence) = 'object'::text",
            name="funder_bindings_recovery_evidence",
        ),
        sa.Index("funder_bindings_scope_idx", "subject_key", "period_start", "enrollment_order"),
    )
    sa.Table(
        "funder_authorities",
        metadata,
        sa.Column("subject_key", sa.Text),
        sa.Column("period_start", sa.Date),
        sa.Column("tenant_name", sa.Text, nullable=False),
        sa.Column("environment", sa.Text, nullable=False),
        sa.Column("shard_key", sa.Text, nullable=False),
        sa.Column("generation", postgresql.UUID, nullable=False),
        sa.Column("epoch", sa.BigInteger, server_default=sa.text("0"), nullable=False),
        sa.Column("replay_cutoff", sa.BigInteger, server_default=sa.text("0"), nullable=False),
        sa.Column("policy_digest", sa.Text, nullable=False),
        sa.Column("cap_usd", sa.Numeric, nullable=False),
        sa.Column("status", sa.Text, nullable=False),
        sa.Column("lease_token", postgresql.UUID),
        sa.Column("lease_until", sa.DateTime(timezone=True)),
        sa.Column("reconciled_at", sa.DateTime(timezone=True)),
        sa.Column("policy_template_id", sa.Text, server_default=sa.text("'default'::text"), nullable=False),
        sa.Column("has_cap_override", sa.Boolean, server_default=sa.text("false"), nullable=False),
        sa.Column("include_unscoped", sa.Boolean, server_default=sa.text("false"), nullable=False),
        sa.Column("opening_revision", sa.BigInteger, server_default=sa.text("0"), nullable=False),
        sa.Column("cap_scope_provider", sa.Text),
        sa.Column("cap_scope_type", sa.Text, info={"open_vocabulary": True}),
        sa.Column("cap_scope_id", sa.Text),
        sa.Column("unscoped_provider", sa.Text),
        sa.Column("rollover_checked_at", sa.DateTime(timezone=True)),
        sa.PrimaryKeyConstraint("subject_key", "period_start"),
        sa.CheckConstraint(
            "cap_usd >= 0::numeric AND cap_usd <= 90071992.54740991 AND cap_usd = trunc(cap_usd, 8)",
            name="funder_authorities_cap_usd_check",
        ),
        sa.CheckConstraint("epoch >= 0", name="funder_authorities_epoch_check"),
        sa.CheckConstraint("opening_revision >= 0", name="funder_authorities_legacy_revision_check"),
        sa.CheckConstraint("EXTRACT(day FROM period_start) = 1::numeric", name="funder_authorities_period_start_check"),
        sa.CheckConstraint("policy_digest ~ '^[0-9a-f]{64}$'::text", name="funder_authorities_policy_digest_check"),
        sa.CheckConstraint("replay_cutoff >= 0", name="funder_authorities_replay_cutoff_check"),
        sa.CheckConstraint("shard_key ~ '^[0-9a-f]{64}$'::text", name="funder_authorities_shard_key_check"),
        sa.CheckConstraint(
            "status = ANY (ARRAY['rebuilding'::text, 'active'::text, 'retired'::text])",
            name="funder_authorities_status_check",
        ),
        sa.CheckConstraint("subject_key ~ '^[0-9a-f]{64}$'::text", name="funder_authorities_subject_key_check"),
        sa.CheckConstraint(
            "cap_scope_provider IS NULL AND cap_scope_type IS NULL AND cap_scope_id IS NULL OR "
            "cap_scope_provider IS NOT NULL AND cap_scope_type IS NOT NULL AND cap_scope_id IS NOT NULL",
            name="funder_cap_scope_complete",
        ),
        sa.Index(
            "funder_authorities_template_idx",
            "policy_template_id",
            "period_start",
            postgresql_where=sa.text("((NOT has_cap_override) AND (status <> 'retired'::text))"),
        ),
    )


def _declare_funder_event_tables(metadata: sa.MetaData) -> None:
    """Funder delivery events, enrollment requests and period retirements."""
    sa.Table(
        "funder_delivery_events",
        metadata,
        sa.Column("event_id", postgresql.UUID, primary_key=True),
        sa.Column(
            "sequence",
            sa.BigInteger,
            server_default=sa.text("nextval('funder_delivery_events_sequence_seq'::regclass)"),
            nullable=False,
        ),
        sa.Column("attempt_id", postgresql.UUID, nullable=False),
        sa.Column("kind", sa.Text, nullable=False),
        sa.Column(
            "transition_phase",
            sa.Text,
            sa.CheckConstraint(
                in_check("transition_phase", FUNDER_DELIVERY_TRANSITION_PHASE_VALUES, nullable=True),
                name="ck_funder_delivery_events_transition_phase",
            ),
        ),
        sa.Column("adjustment_key", sa.Text),
        sa.Column("previous_digest", sa.Text),
        sa.Column("outcome_digest", sa.Text, nullable=False),
        sa.Column("budget_charge_usd", sa.Numeric, nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("delivered_generation", postgresql.UUID),
        sa.Column("failures", sa.Integer, server_default=sa.text("0"), nullable=False),
        sa.Column("next_retry_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("claim_token", postgresql.UUID),
        sa.Column("claim_until", sa.DateTime(timezone=True)),
        sa.Column("estimated_ceiling", sa.Boolean, server_default=sa.text("false"), nullable=False),
        sa.ForeignKeyConstraint(["adjustment_key"], ["llm_usage_adjustments.adjustment_key"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["attempt_id"], ["funder_attempt_bindings.attempt_id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(
            ["attempt_id", "transition_phase"],
            ["provider_attempt_transitions.attempt_id", "provider_attempt_transitions.phase"],
        ),
        sa.UniqueConstraint("adjustment_key", name="funder_delivery_events_adjustment_key_key"),
        sa.UniqueConstraint(
            "attempt_id", "transition_phase", name="funder_delivery_events_attempt_id_transition_phase_key"
        ),
        sa.UniqueConstraint("sequence", name="funder_delivery_events_sequence_key"),
        sa.CheckConstraint(
            "budget_charge_usd >= 0::numeric AND budget_charge_usd <= 90071992.54740991 AND budget_charge_usd = "
            "trunc(budget_charge_usd, 8)",
            name="funder_delivery_events_budget_charge_usd_check",
        ),
        sa.CheckConstraint(
            "kind = 'settle'::text AND transition_phase IS NOT NULL AND transition_phase = 'settled'::text AND "
            "adjustment_key IS NULL AND NOT estimated_ceiling OR kind = 'release'::text AND transition_phase IS "
            "NOT NULL AND transition_phase = 'rejected'::text AND adjustment_key IS NULL AND budget_charge_usd "
            "= 0::numeric AND NOT estimated_ceiling OR kind = 'correct'::text AND transition_phase IS NULL AND "
            "adjustment_key IS NOT NULL AND previous_digest IS NOT NULL AND NOT estimated_ceiling OR kind = "
            "'expire'::text AND transition_phase IS NULL AND adjustment_key IS NULL AND previous_digest IS NULL "
            "AND (estimated_ceiling OR budget_charge_usd = 0::numeric)",
            name="funder_delivery_events_check",
        ),
        sa.CheckConstraint("failures >= 0", name="funder_delivery_events_failures_check"),
        sa.CheckConstraint(
            "kind = ANY (ARRAY['settle'::text, 'release'::text, 'correct'::text, 'expire'::text])",
            name="funder_delivery_events_kind_check",
        ),
        sa.CheckConstraint(
            "outcome_digest ~ '^[0-9a-f]{64}$'::text", name="funder_delivery_events_outcome_digest_check"
        ),
        sa.CheckConstraint(
            "previous_digest ~ '^[0-9a-f]{64}$'::text", name="funder_delivery_events_previous_digest_check"
        ),
        sa.Index("funder_delivery_attempt_idx", "attempt_id", sa.column("sequence").desc()),
        sa.Index(
            "funder_delivery_due_idx",
            "next_retry_at",
            "sequence",
            postgresql_where=sa.text("(delivered_generation IS NULL)"),
        ),
        sa.Index(
            "funder_delivery_expiry_once",
            "attempt_id",
            unique=True,
            postgresql_where=sa.text("(kind = 'expire'::text)"),
        ),
    )
    sa.Table(
        "funder_enrollment_requests",
        metadata,
        sa.Column("tenant_name", sa.Text),
        sa.Column("subject_key", sa.Text),
        sa.Column("period_start", sa.Date),
        sa.Column("environment", sa.Text, nullable=False),
        sa.Column("context", postgresql.JSONB, nullable=False),
        sa.Column(
            "next_run_at", sa.DateTime(timezone=True), server_default=sa.text("clock_timestamp()"), nullable=False
        ),
        sa.Column("lease_token", postgresql.UUID),
        sa.Column("lease_until", sa.DateTime(timezone=True)),
        sa.Column("last_error", sa.Text),
        sa.PrimaryKeyConstraint("tenant_name", "subject_key", "period_start"),
        sa.CheckConstraint("(lease_token IS NULL) = (lease_until IS NULL)", name="funder_enrollment_requests_check"),
        sa.CheckConstraint(
            "jsonb_typeof(context) = 'object'::text AND octet_length(context::text) <= 32768",
            name="funder_enrollment_requests_context_check",
        ),
        sa.CheckConstraint("length(last_error) <= 512", name="funder_enrollment_requests_last_error_check"),
        sa.CheckConstraint(
            "EXTRACT(day FROM period_start) = 1::numeric", name="funder_enrollment_requests_period_start_check"
        ),
        sa.CheckConstraint("subject_key ~ '^[0-9a-f]{64}$'::text", name="funder_enrollment_requests_subject_key_check"),
        sa.Index("funder_enrollment_requests_due", "tenant_name", "environment", "next_run_at", "subject_key"),
    )
    sa.Table(
        "funder_period_retirements",
        metadata,
        sa.Column("run_id", postgresql.UUID, primary_key=True),
        sa.Column("close_epoch", sa.BigInteger, nullable=False),
        sa.Column("generation_cursor", postgresql.UUID),
        sa.Column("binding_cursor", sa.BigInteger, server_default=sa.text("0"), nullable=False),
        sa.Column("event_cursor", sa.BigInteger, server_default=sa.text("0"), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("completed_at", sa.DateTime(timezone=True)),
        sa.Column("member_compacted_at", sa.DateTime(timezone=True)),
        sa.ForeignKeyConstraint(["run_id"], ["funder_rebuild_runs.run_id"], ondelete="RESTRICT"),
        sa.CheckConstraint("binding_cursor >= 0", name="funder_period_retirements_binding_cursor_check"),
        sa.CheckConstraint("close_epoch > 0", name="funder_period_retirements_close_epoch_check"),
        sa.CheckConstraint("event_cursor >= 0", name="funder_period_retirements_event_cursor_check"),
        sa.Index(
            "funder_period_retirements_pending_idx",
            "started_at",
            "run_id",
            postgresql_where=sa.text("(completed_at IS NULL)"),
        ),
        sa.Index(
            "funder_period_member_pending_idx",
            "started_at",
            "run_id",
            postgresql_where=sa.text("(completed_at IS NOT NULL AND member_compacted_at IS NULL)"),
        ),
    )


def _declare_funder_policy_tables(metadata: sa.MetaData) -> None:
    """Funder policy changes and rebuild runs."""
    sa.Table(
        "funder_policy_changes",
        metadata,
        sa.Column("change_id", postgresql.UUID, primary_key=True),
        sa.Column("subject_key", sa.Text, nullable=False),
        sa.Column("period_start", sa.Date, nullable=False),
        sa.Column("generation", postgresql.UUID, nullable=False),
        sa.Column("epoch", sa.BigInteger, nullable=False),
        sa.Column("previous_digest", sa.Text, nullable=False),
        sa.Column("previous_cap_usd", sa.Numeric, nullable=False),
        sa.Column("target_digest", sa.Text, nullable=False),
        sa.Column("target_cap_usd", sa.Numeric, nullable=False),
        sa.Column("actor", sa.Text, nullable=False),
        sa.Column("reason", sa.Text, nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("next_retry_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("applied_at", sa.DateTime(timezone=True)),
        sa.ForeignKeyConstraint(
            ["subject_key", "period_start"],
            ["funder_authorities.subject_key", "funder_authorities.period_start"],
            ondelete="RESTRICT",
        ),
        sa.UniqueConstraint(
            "subject_key", "period_start", "epoch", name="funder_policy_changes_subject_key_period_start_epoch_key"
        ),
        sa.CheckConstraint("actor <> ''::text AND actor = btrim(actor)", name="funder_policy_changes_actor_check"),
        sa.CheckConstraint(
            "target_digest ~ '^[0-9a-f]{64}$'::text AND target_digest <> previous_digest",
            name="funder_policy_changes_check",
        ),
        sa.CheckConstraint(
            "epoch > 0 AND epoch <= '9007199254740991'::bigint", name="funder_policy_changes_epoch_check"
        ),
        sa.CheckConstraint(
            "previous_cap_usd >= 0::numeric AND previous_cap_usd <= 90071992.54740991 AND previous_cap_usd = "
            "trunc(previous_cap_usd, 8)",
            name="funder_policy_changes_previous_cap_usd_check",
        ),
        sa.CheckConstraint(
            "previous_digest ~ '^[0-9a-f]{64}$'::text", name="funder_policy_changes_previous_digest_check"
        ),
        sa.CheckConstraint("reason <> ''::text AND reason = btrim(reason)", name="funder_policy_changes_reason_check"),
        sa.CheckConstraint(
            "target_cap_usd >= 0::numeric AND target_cap_usd <= 90071992.54740991 AND target_cap_usd = "
            "trunc(target_cap_usd, 8)",
            name="funder_policy_changes_target_cap_usd_check",
        ),
        sa.Index(
            "funder_policy_changes_due_idx",
            "next_retry_at",
            "change_id",
            postgresql_where=sa.text("(applied_at IS NULL)"),
        ),
    )
    sa.Table(
        "funder_rebuild_runs",
        metadata,
        sa.Column("run_id", postgresql.UUID, primary_key=True),
        sa.Column("subject_key", sa.Text, nullable=False),
        sa.Column("period_start", sa.Date, nullable=False),
        sa.Column("epoch", sa.BigInteger, nullable=False),
        sa.Column("generation", postgresql.UUID, nullable=False),
        sa.Column("previous_generation", postgresql.UUID, nullable=False),
        sa.Column("actor", sa.Text, nullable=False),
        sa.Column("reason", sa.Text, nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("completed_at", sa.DateTime(timezone=True)),
        sa.Column("event_cutoff", sa.BigInteger, nullable=False),
        sa.Column("enrollment_cutoff", sa.BigInteger, nullable=False),
        sa.Column("checksum", sa.Text),
        sa.Column("settled_usd", sa.Numeric),
        sa.Column("reserved_usd", sa.Numeric),
        sa.Column("active_attempts", sa.Integer),
        sa.Column("checkpoint_cursor", sa.BigInteger, server_default=sa.text("0"), nullable=False),
        sa.Column("checkpoint_checksum", sa.Text),
        sa.Column("checkpoint_settled", sa.Numeric, server_default=sa.text("0"), nullable=False),
        sa.Column("checkpoint_reserved", sa.Numeric, server_default=sa.text("0"), nullable=False),
        sa.Column("checkpoint_active", sa.Integer, server_default=sa.text("0"), nullable=False),
        sa.Column("retired_binding_cursor", sa.BigInteger, server_default=sa.text("0"), nullable=False),
        sa.Column("retired_event_cursor", sa.BigInteger, server_default=sa.text("0"), nullable=False),
        sa.Column("retired_at", sa.DateTime(timezone=True)),
        sa.Column("opening_revision", sa.BigInteger, server_default=sa.text("0"), nullable=False),
        sa.Column("opening_settled_usd", sa.Numeric, server_default=sa.text("0"), nullable=False),
        sa.ForeignKeyConstraint(
            ["subject_key", "period_start"], ["funder_authorities.subject_key", "funder_authorities.period_start"]
        ),
        sa.UniqueConstraint(
            "subject_key", "period_start", "epoch", name="funder_rebuild_runs_subject_key_period_start_epoch_key"
        ),
        sa.CheckConstraint("actor <> ''::text AND actor = btrim(actor)", name="funder_rebuild_runs_actor_check"),
        sa.CheckConstraint("checksum ~ '^[0-9a-f]{64}$'::text", name="funder_rebuild_runs_checksum_check"),
        sa.CheckConstraint("reason <> ''::text AND reason = btrim(reason)", name="funder_rebuild_runs_reason_check"),
    )


def _declare_backfill_and_exposure_tables(metadata: sa.MetaData) -> None:
    """Guardrail backfill markers and historical exposure exclusions/holds."""
    sa.Table(
        "guardrail_assignment_runtime_backfill",
        metadata,
        sa.Column(
            "agent_id",
            sa.String(255),
            info={"fk_exempt": "backfill-state: migration 0158 bookkeeping; records pre-migration ids"},
        ),
        sa.Column(
            "guardrail_id",
            postgresql.UUID,
            info={"fk_exempt": "backfill-state: migration 0158 bookkeeping; records pre-migration ids"},
        ),
        sa.Column("deactivated_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("agent_id", "guardrail_id"),
    )
    sa.Table(
        "guardrail_runtime_catalog_backfill",
        metadata,
        sa.Column(
            "guardrail_id",
            postgresql.UUID,
            primary_key=True,
            info={"fk_exempt": "backfill-state: migration 0158 bookkeeping; records pre-migration ids"},
        ),
        sa.Column("enabled", sa.Boolean, nullable=False),
        sa.Column("default_enabled", sa.Boolean, nullable=False),
    )
    sa.Table(
        "historical_exposure_exclusions",
        metadata,
        sa.Column("attempt_id", postgresql.UUID, primary_key=True),
        sa.Column("tenant_name", sa.Text, nullable=False),
        sa.Column("environment", sa.Text, nullable=False),
        sa.Column("subject_key", sa.Text, nullable=False),
        sa.Column("period_start", sa.Date, nullable=False),
        sa.Column("generation", postgresql.UUID, nullable=False),
        sa.Column("evidence_digest", sa.Text, nullable=False),
        sa.Column("actor", sa.Text, nullable=False),
        sa.Column("reason", sa.Text, nullable=False),
        sa.Column("approval_reference", sa.Text, nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.text("clock_timestamp()"), nullable=False
        ),
        sa.ForeignKeyConstraint(["attempt_id"], ["provider_attempt_evidence.attempt_id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(
            ["subject_key", "period_start"],
            ["funder_authorities.subject_key", "funder_authorities.period_start"],
            ondelete="RESTRICT",
        ),
        sa.CheckConstraint(
            "length(actor) >= 1 AND length(actor) <= 512 AND actor = btrim(actor)",
            name="historical_exposure_exclusions_actor_check",
        ),
        sa.CheckConstraint(
            "length(approval_reference) >= 1 AND length(approval_reference) <= 512 AND approval_reference = "
            "btrim(approval_reference)",
            name="historical_exposure_exclusions_approval_reference_check",
        ),
        sa.CheckConstraint(
            "evidence_digest ~ '^[0-9a-f]{64}$'::text", name="historical_exposure_exclusions_evidence_digest_check"
        ),
        sa.CheckConstraint(
            "length(reason) >= 1 AND length(reason) <= 512 AND reason = btrim(reason)",
            name="historical_exposure_exclusions_reason_check",
        ),
        sa.Index("historical_exclusion_scope_idx", "subject_key", "period_start"),
    )
    sa.Table(
        "historical_exposure_holds",
        metadata,
        sa.Column("attempt_id", postgresql.UUID, primary_key=True),
        sa.Column("tenant_name", sa.Text, nullable=False),
        sa.Column("environment", sa.Text, nullable=False),
        sa.Column("subject_key", sa.Text, nullable=False),
        sa.Column("period_start", sa.Date, nullable=False),
        sa.Column("generation", postgresql.UUID, nullable=False),
        sa.Column("evidence_digest", sa.Text, nullable=False),
        sa.Column("exposure_usd", sa.Numeric, nullable=False),
        sa.Column("actor", sa.Text, nullable=False),
        sa.Column("reason", sa.Text, nullable=False),
        sa.Column("approval_reference", sa.Text, nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.text("clock_timestamp()"), nullable=False
        ),
        sa.ForeignKeyConstraint(["attempt_id"], ["provider_attempt_evidence.attempt_id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(
            ["subject_key", "period_start"],
            ["funder_authorities.subject_key", "funder_authorities.period_start"],
            ondelete="RESTRICT",
        ),
        sa.CheckConstraint(
            "length(actor) >= 1 AND length(actor) <= 512 AND actor = btrim(actor)",
            name="historical_exposure_holds_actor_check",
        ),
        sa.CheckConstraint(
            "length(approval_reference) >= 1 AND length(approval_reference) <= 512 AND approval_reference = "
            "btrim(approval_reference)",
            name="historical_exposure_holds_approval_reference_check",
        ),
        sa.CheckConstraint(
            "evidence_digest ~ '^[0-9a-f]{64}$'::text", name="historical_exposure_holds_evidence_digest_check"
        ),
        sa.CheckConstraint(
            "exposure_usd > 0::numeric AND exposure_usd <= 90071992.54740991 AND exposure_usd = trunc(exposure_usd, 8)",
            name="historical_exposure_holds_exposure_usd_check",
        ),
        sa.CheckConstraint(
            "length(reason) >= 1 AND length(reason) <= 512 AND reason = btrim(reason)",
            name="historical_exposure_holds_reason_check",
        ),
        sa.Index("historical_exposure_scope_idx", "subject_key", "period_start"),
    )


def _declare_retained_evidence_tables(metadata: sa.MetaData) -> None:
    """Legacy cutoff, rejected-admission archive and system catalog state."""
    sa.Table(
        "legacy_attempt_cutoff",
        metadata,
        sa.Column("attempt_id", postgresql.UUID, primary_key=True),
        sa.Column("accepted_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("source_row", postgresql.JSONB, nullable=False),
        sa.ForeignKeyConstraint(["attempt_id"], ["provider_attempt_evidence.attempt_id"]),
    )
    sa.Table(
        "rejected_admission_usage_archive",
        metadata,
        sa.Column("usage_event_key", sa.Text),
        sa.Column("usage_event_digest", sa.Text),
        sa.Column("attempt_id", postgresql.UUID, nullable=False),
        sa.Column("payload", postgresql.JSONB, nullable=False),
        sa.Column("archived_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.PrimaryKeyConstraint("usage_event_key", "usage_event_digest"),
        sa.ForeignKeyConstraint(["attempt_id"], ["provider_attempt_evidence.attempt_id"]),
    )
    sa.Table(
        "system_catalog_state",
        metadata,
        sa.Column(
            "id",
            sa.Integer,
            server_default=sa.text("nextval('system_catalog_state_id_seq'::regclass)"),
            primary_key=True,
        ),
        sa.Column("desired_revision", sa.String(64), nullable=False),
        sa.Column("completed_revision", sa.String(64)),
        sa.Column("compatible_revisions", postgresql.JSONB, server_default=sa.text("'[]'::jsonb"), nullable=False),
        sa.Column("schema_heads", postgresql.JSONB),
        sa.Column("completed_at", sa.DateTime(timezone=True)),
        sa.Column("lease_owner", sa.String(64)),
        sa.Column("lease_expires_at", sa.DateTime(timezone=True)),
        sa.CheckConstraint("id = 1", name="system_catalog_state_singleton"),
    )


def _declare_retired_budget_identity_tables(metadata: sa.MetaData) -> None:
    """``RETIRED_TABLES``: 0195 budget subjects, dimension sets, reporting lineages and singletons."""
    # Opaque provider-owned enforcement or attribution identity.
    sa.Table(
        "budget_subjects",
        metadata,
        sa.Column("subject_key", sa.Text, primary_key=True),
        sa.Column("provider", sa.Text, nullable=False),
        sa.Column("subject_type", sa.Text, nullable=False, info={"open_vocabulary": True}),
        sa.Column("subject_id", sa.Text, nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint(
            "provider <> '' AND provider = btrim(provider) AND subject_type <> '' AND subject_type = "
            "btrim(subject_type) AND subject_id <> '' AND subject_id = btrim(subject_id)",
            name="budget_subjects_identity_check",
        ),
        sa.CheckConstraint(
            "length(subject_key) = 64",
            name="budget_subjects_key_check",
        ),
        sa.UniqueConstraint("provider", "subject_type", "subject_id"),
    )
    # Canonical registered dimension tuple used by counters and rollups.
    sa.Table(
        "budget_dimension_sets",
        metadata,
        sa.Column("dimension_set_key", sa.Text, primary_key=True),
        sa.Column("schema_version", sa.SmallInteger, nullable=False),
        sa.Column("dimensions", postgresql.JSONB, nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint(
            "length(dimension_set_key) = 64 AND schema_version > 0 AND jsonb_typeof(dimensions) = 'object'",
            name="budget_dimension_sets_check",
        ),
    )
    # Typed member projection for indexed dimension reads.
    sa.Table(
        "budget_dimension_set_members",
        metadata,
        sa.Column(
            "dimension_set_key",
            sa.Text,
            sa.ForeignKey("budget_dimension_sets.dimension_set_key", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("dimension_name", sa.Text, primary_key=True),
        sa.Column("dimension_value", sa.Text, nullable=False),
        sa.CheckConstraint(
            "dimension_name <> '' AND dimension_name = btrim(dimension_name) AND dimension_value <> '' AND "
            "dimension_value = btrim(dimension_value)",
            name="budget_dimension_set_members_check",
        ),
    )
    # Immutable call-time reporting ancestry document.
    sa.Table(
        "budget_reporting_lineages",
        metadata,
        sa.Column("lineage_key", sa.Text, primary_key=True),
        sa.Column("schema_version", sa.SmallInteger, nullable=False),
        sa.Column("lineage_document", postgresql.JSONB, nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint(
            "length(lineage_key) = 64 AND schema_version > 0 AND jsonb_typeof(lineage_document) = 'array'",
            name="budget_reporting_lineages_check",
        ),
    )
    # Typed immutable lineage member used by entitlement-bound reports.
    sa.Table(
        "budget_reporting_lineage_members",
        metadata,
        sa.Column(
            "lineage_key",
            sa.Text,
            sa.ForeignKey("budget_reporting_lineages.lineage_key", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("ordinal", sa.SmallInteger, primary_key=True),
        sa.Column("provider", sa.Text, nullable=False),
        sa.Column("subject_type", sa.Text, nullable=False, info={"open_vocabulary": True}),
        sa.Column("subject_id", sa.Text, nullable=False),
        sa.CheckConstraint(
            "ordinal >= 0 AND provider <> '' AND provider = btrim(provider) AND subject_type <> '' AND "
            "subject_type = btrim(subject_type) AND subject_id <> '' AND subject_id = btrim(subject_id)",
            name="budget_reporting_lineage_members_check",
        ),
    )
    # Fenced resumable activation state for one tenant database.
    sa.Table(
        "budget_schema_state",
        metadata,
        sa.Column("singleton_id", sa.SmallInteger, primary_key=True, server_default=sa.text("1")),
        sa.Column("state", sa.Text, nullable=False),
        sa.Column("owner_generation", sa.BigInteger, nullable=False, server_default=sa.text("0")),
        sa.Column("compatible_writer_generation", sa.BigInteger, nullable=False, server_default=sa.text("0")),
        sa.Column("source_snapshot", postgresql.JSONB, nullable=True),
        sa.Column("source_cursor", postgresql.JSONB, nullable=True),
        sa.Column("stable_boundary", postgresql.JSONB, nullable=True),
        sa.Column("rows_captured", sa.BigInteger, nullable=False, server_default=sa.text("0")),
        sa.Column("rows_backfilled", sa.BigInteger, nullable=False, server_default=sa.text("0")),
        sa.Column("rows_replayed", sa.BigInteger, nullable=False, server_default=sa.text("0")),
        sa.Column("policy_digest", sa.Text, nullable=True),
        sa.Column("reconciliation_digest", sa.Text, nullable=True),
        sa.Column("error_state", postgresql.JSONB, nullable=True),
        sa.Column("lease_owner", sa.Text, nullable=True),
        sa.Column("lease_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("activated_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint(
            "owner_generation >= 0 AND compatible_writer_generation >= 0 AND rows_captured >= 0 AND "
            "rows_backfilled >= 0 AND rows_replayed >= 0",
            name="budget_schema_state_counts_check",
        ),
        sa.CheckConstraint(
            "singleton_id = 1",
            name="budget_schema_state_singleton_check",
        ),
        sa.CheckConstraint(
            "state IN ( 'schema_ready', 'capture_ready', 'backfilling', 'catching_up', 'validating', "
            "'cutover_fenced', 'active', 'failed' )",
            name="budget_schema_state_value_check",
        ),
    )
    # PostgreSQL-authorized Redis admission epoch and recovery fence.
    sa.Table(
        "budget_redis_state",
        metadata,
        sa.Column("singleton_id", sa.SmallInteger, primary_key=True, server_default=sa.text("1")),
        sa.Column("redis_epoch", sa.BigInteger, nullable=False, server_default=sa.text("1")),
        sa.Column("state", sa.Text, nullable=False, server_default=sa.text("'recovering'")),
        sa.Column("recovery_generation", sa.BigInteger, nullable=False, server_default=sa.text("0")),
        sa.Column("recovery_digest", sa.Text, nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint(
            "redis_epoch > 0 AND recovery_generation >= 0 AND state IN ('active', 'recovering', 'fenced') "
            "AND (recovery_digest IS NULL OR length(recovery_digest) = 64)",
            name="budget_redis_state_check",
        ),
        sa.CheckConstraint(
            "singleton_id = 1",
            name="budget_redis_state_singleton_check",
        ),
    )


def _declare_retired_budget_balance_tables(metadata: sa.MetaData) -> None:
    """``RETIRED_TABLES``: 0195 projection cursors, monthly balances and the legacy capture."""
    # Transactional keyset cursor for an asynchronous budget projection.
    sa.Table(
        "budget_projection_cursors",
        metadata,
        sa.Column("projection_name", sa.Text, primary_key=True),
        sa.Column(
            "cursor_created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("'-infinity'::timestamp with time zone"),
        ),
        sa.Column(
            "cursor_event_id",
            postgresql.UUID(as_uuid=True),
            nullable=False,
            server_default=sa.text("'00000000-0000-0000-0000-000000000000'::uuid"),
        ),
        sa.Column("version", sa.BigInteger, nullable=False, server_default=sa.text("1")),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint(
            "projection_name <> '' AND projection_name = btrim(projection_name) AND version > 0",
            name="budget_projection_cursors_check",
        ),
    )
    # Small authoritative monthly state updated only by refill and settlement folds.
    sa.Table(
        "budget_monthly_balances",
        metadata,
        sa.Column("period_start", sa.Date, primary_key=True),
        sa.Column("counter_key", sa.Text, primary_key=True),
        sa.Column("subject_key", sa.Text, sa.ForeignKey("budget_subjects.subject_key"), nullable=False),
        sa.Column(
            "counter_kind",
            sa.Text,
            sa.CheckConstraint(
                in_check("counter_kind", BUDGET_COUNTER_KIND_VALUES), name="ck_budget_monthly_balances_counter_kind"
            ),
            nullable=False,
        ),
        sa.Column(
            "dimension_set_key", sa.Text, sa.ForeignKey("budget_dimension_sets.dimension_set_key"), nullable=False
        ),
        sa.Column("monthly_cap_usd", sa.Numeric(20, 8), nullable=False),
        sa.Column("policy_fingerprint", sa.Text, nullable=False),
        sa.Column("counter_generation", sa.BigInteger, nullable=False, server_default=sa.text("1")),
        sa.Column("redis_recovery_generation", sa.BigInteger, nullable=False, server_default=sa.text("0")),
        sa.Column("published_redis_epoch", sa.BigInteger, nullable=False, server_default=sa.text("0")),
        sa.Column("committed_cost_usd", sa.Numeric(), nullable=False, server_default=sa.text("0")),
        sa.Column("unsettled_reserved_usd", sa.Numeric(20, 8), nullable=False, server_default=sa.text("0")),
        sa.Column("outstanding_granted_usd", sa.Numeric(20, 8), nullable=False, server_default=sa.text("0")),
        sa.Column("retained_recovery_usd", sa.Numeric(20, 8), nullable=False, server_default=sa.text("0")),
        sa.Column("settlement_watermark", sa.BigInteger, nullable=False, server_default=sa.text("0")),
        sa.Column("next_grant_sequence", sa.BigInteger, nullable=False, server_default=sa.text("1")),
        sa.Column("request_count", sa.BigInteger, nullable=False, server_default=sa.text("0")),
        sa.Column("over_limit", sa.Boolean, nullable=False, server_default=sa.false()),
        sa.Column("version", sa.BigInteger, nullable=False, server_default=sa.text("1")),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint(
            "length(counter_key) = 64 AND length(subject_key) = 64 AND length(dimension_set_key) = 64 AND "
            "length(policy_fingerprint) = 64 AND counter_kind <> '' AND counter_kind = btrim(counter_kind)",
            name="budget_monthly_balances_key_check",
        ),
        sa.CheckConstraint(
            "monthly_cap_usd >= 0 AND committed_cost_usd >= 0 AND unsettled_reserved_usd >= 0 AND "
            "outstanding_granted_usd >= 0 AND retained_recovery_usd >= 0",
            name="budget_monthly_balances_money_check",
        ),
        sa.CheckConstraint(
            "counter_generation > 0 AND redis_recovery_generation >= 0 AND published_redis_epoch >= 0 AND "
            "settlement_watermark >= 0 AND next_grant_sequence > 0 AND request_count >= 0 AND version > 0",
            name="budget_monthly_balances_state_check",
        ),
        sa.Index("budget_monthly_balances_subject_period_idx", "subject_key", "period_start", "counter_kind"),
        sa.Index(
            "budget_monthly_balances_recovery_generation_idx",
            "redis_recovery_generation",
            "period_start",
            "counter_key",
        ),
        sa.Index(
            "budget_monthly_balances_published_epoch_idx",
            "published_redis_epoch",
            "period_start",
            "counter_key",
        ),
        sa.Index(
            "budget_monthly_balances_retained_recovery_idx",
            "period_start",
            "counter_key",
            postgresql_where=sa.text("retained_recovery_usd > 0"),
        ),
    )
    # Bounded transition queue for live legacy spend writes during activation.
    sa.Table(
        "budget_legacy_capture",
        metadata,
        sa.Column("capture_id", sa.BigInteger, sa.Identity(always=True), primary_key=True),
        sa.Column("source_table", sa.Text, nullable=False),
        sa.Column("source_id", sa.Text, nullable=False),
        sa.Column("source_period_start", sa.Date, nullable=False),
        sa.Column("source_updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("processed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("captured_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint(
            "source_table IN ('llm_usage_events', 'persistence_outbox') AND source_id <> '' AND source_id = "
            "btrim(source_id)",
            name="budget_legacy_capture_source_check",
        ),
        sa.UniqueConstraint("source_table", "source_id"),
        sa.Index(
            "budget_legacy_capture_pending_idx",
            "capture_id",
            postgresql_where=sa.text("processed_at IS NULL"),
        ),
    )


def _declare_retired_budget_operation_tables(metadata: sa.MetaData) -> None:
    """``RETIRED_TABLES``: 0195 capacity grants and budget operations."""
    # Partitioned fenced transfer of durable capacity to one Redis epoch.
    sa.Table(
        "budget_capacity_grants",
        metadata,
        sa.Column("period_start", sa.Date, primary_key=True),
        sa.Column(
            "grant_id", postgresql.UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()")
        ),
        sa.Column("counter_key", sa.Text, nullable=False),
        sa.Column("counter_generation", sa.BigInteger, nullable=False),
        sa.Column("policy_fingerprint", sa.Text, nullable=False),
        sa.Column("redis_epoch", sa.BigInteger, nullable=False),
        sa.Column("refill_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("grant_sequence", sa.BigInteger, nullable=False),
        sa.Column("settlement_watermark", sa.BigInteger, nullable=False),
        sa.Column("capacity_usd", sa.Numeric(20, 8), nullable=False),
        sa.Column("reclaimed_capacity_usd", sa.Numeric(20, 8), nullable=False, server_default=sa.text("0")),
        sa.Column("proof_digest", sa.Text, nullable=False),
        sa.Column("state", sa.Text, nullable=False, server_default=sa.text("'issued'")),
        sa.Column("issued_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("applied_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("reclaimed_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "counter_generation > 0 AND redis_epoch > 0 AND grant_sequence > 0 AND settlement_watermark >= 0 "
            "AND capacity_usd >= 0 AND reclaimed_capacity_usd >= 0 AND reclaimed_capacity_usd <= "
            "capacity_usd AND length(policy_fingerprint) = 64 AND length(proof_digest) = 64 AND state IN "
            "('issued', 'applied', 'reclaimed', 'fenced')",
            name="budget_capacity_grants_check",
        ),
        sa.ForeignKeyConstraint(
            ["period_start", "counter_key"],
            ["budget_monthly_balances.period_start", "budget_monthly_balances.counter_key"],
        ),
        sa.UniqueConstraint("period_start", "counter_key", "counter_generation", "redis_epoch", "grant_sequence"),
        sa.UniqueConstraint("period_start", "counter_key", "counter_generation", "redis_epoch", "refill_id"),
        sa.UniqueConstraint("period_start", "proof_digest"),
        sa.Index(
            "budget_capacity_grants_recovery_idx",
            "period_start",
            "state",
            "expires_at",
            "grant_id",
            postgresql_where=sa.text("state IN ('issued', 'applied')"),
        ),
        sa.Index(
            "budget_capacity_grants_epoch_recovery_idx",
            "redis_epoch",
            "period_start",
            "grant_id",
            postgresql_where=sa.text("state IN ('issued', 'applied')"),
        ),
        postgresql_partition_by="RANGE (period_start)",
    )
    # Partitioned append-oriented pre-provider and settlement journal.
    sa.Table(
        "budget_operations",
        metadata,
        sa.Column("period_start", sa.Date, primary_key=True),
        sa.Column(
            "operation_id", postgresql.UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()")
        ),
        sa.Column("event_key", sa.Text, nullable=False),
        sa.Column("tenant_shard_key", sa.Text, nullable=False),
        sa.Column("subject_key", sa.Text, sa.ForeignKey("budget_subjects.subject_key"), nullable=False),
        sa.Column("attribution_subject_key", sa.Text, sa.ForeignKey("budget_subjects.subject_key"), nullable=False),
        sa.Column("state", sa.Text, nullable=False, server_default=sa.text("'planned'")),
        sa.Column("policy_id", sa.Text, nullable=False),
        sa.Column("policy_version", sa.BigInteger, nullable=False),
        sa.Column("policy_digest", sa.Text, nullable=False),
        sa.Column("pricing_version", sa.Text, nullable=False),
        sa.Column("redis_epoch", sa.BigInteger, nullable=False),
        sa.Column("reservation_token", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("attempt_snapshot", postgresql.JSONB, nullable=True),
        sa.Column("reserved_cost_usd", sa.Numeric(20, 8), nullable=False),
        sa.Column("actual_cost_usd", sa.Numeric(), nullable=True),
        sa.Column("actual_over_reserve", sa.Boolean, nullable=False, server_default=sa.false()),
        sa.Column("outcome_certainty", sa.Text, nullable=False, server_default=sa.text("'not_invoked'")),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("provider_started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("settled_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("released_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "length(tenant_shard_key) = 64 AND length(policy_digest) = 64 AND policy_id <> '' AND policy_id "
            "= btrim(policy_id) AND policy_version > 0 AND pricing_version <> '' AND pricing_version = "
            "btrim(pricing_version) AND redis_epoch > 0 AND reserved_cost_usd >= 0 AND (attempt_snapshot IS "
            "NULL OR jsonb_typeof(attempt_snapshot) = 'object') AND (actual_cost_usd IS NULL OR "
            "actual_cost_usd >= 0) AND state IN ('planned', 'reserved', 'settled', 'proven_no_spend', "
            "'recovery_required') AND outcome_certainty IN ('not_invoked', 'billable', 'proven_no_spend', "
            "'uncertain')",
            name="budget_operations_check",
        ),
        sa.UniqueConstraint("period_start", "event_key"),
        sa.UniqueConstraint("period_start", "reservation_token"),
        sa.Index(
            "budget_operations_recovery_idx",
            "period_start",
            "expires_at",
            "operation_id",
            postgresql_where=sa.text("state IN ('planned', 'reserved', 'recovery_required')"),
        ),
        postgresql_partition_by="RANGE (period_start)",
    )


def _declare_retired_budget_counter_tables(metadata: sa.MetaData) -> None:
    """``RETIRED_TABLES``: 0195 operation counters, counter events and usage rollups."""
    # Partition-aware reservation allocation for one operation counter.
    sa.Table(
        "budget_operation_counters",
        metadata,
        sa.Column("period_start", sa.Date, primary_key=True),
        sa.Column("operation_id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("counter_key", sa.Text, primary_key=True),
        sa.Column("counter_generation", sa.BigInteger, nullable=False),
        sa.Column("redis_epoch", sa.BigInteger, nullable=False),
        sa.Column("grant_sequence_watermark", sa.BigInteger, nullable=False),
        sa.Column("reservation_digest", sa.Text, nullable=False),
        sa.Column("reserved_cost_usd", sa.Numeric(20, 8), nullable=False),
        sa.Column("actual_cost_usd", sa.Numeric(), nullable=True),
        sa.CheckConstraint(
            "length(counter_key) = 64 AND length(reservation_digest) = 64 AND counter_generation > 0 AND "
            "redis_epoch > 0 AND grant_sequence_watermark >= 0 AND reserved_cost_usd >= 0 AND "
            "(actual_cost_usd IS NULL OR actual_cost_usd >= 0)",
            name="budget_operation_counters_check",
        ),
        sa.ForeignKeyConstraint(
            ["period_start", "operation_id"],
            ["budget_operations.period_start", "budget_operations.operation_id"],
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["period_start", "counter_key"],
            ["budget_monthly_balances.period_start", "budget_monthly_balances.counter_key"],
        ),
        sa.Index(
            "budget_operation_counters_reconcile_idx",
            "period_start",
            "counter_key",
            "counter_generation",
            "operation_id",
        ),
        postgresql_partition_by="RANGE (period_start)",
    )
    # Partitioned append-only reservation and settlement transition.
    sa.Table(
        "budget_counter_events",
        metadata,
        sa.Column("period_start", sa.Date, primary_key=True),
        sa.Column(
            "event_id", postgresql.UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()")
        ),
        sa.Column("settlement_sequence", sa.BigInteger, sa.Identity(always=True), nullable=False),
        sa.Column("operation_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("counter_key", sa.Text, nullable=False),
        sa.Column("redis_epoch", sa.BigInteger, nullable=False),
        sa.Column("counter_generation", sa.BigInteger, nullable=False),
        sa.Column("event_kind", sa.Text, nullable=False),
        sa.Column("reserved_cost_usd", sa.Numeric(20, 8), nullable=False),
        sa.Column("actual_cost_usd", sa.Numeric(), nullable=True),
        sa.Column("redis_capacity_returned", sa.Boolean, nullable=False, server_default=sa.false()),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint(
            "redis_epoch > 0 AND counter_generation > 0 AND reserved_cost_usd >= 0 AND (actual_cost_usd IS "
            "NULL OR actual_cost_usd >= 0) AND event_kind IN ('reserved', 'settled', 'released', "
            "'recovery_required', 'correction')",
            name="budget_counter_events_check",
        ),
        sa.ForeignKeyConstraint(
            ["period_start", "operation_id", "counter_key"],
            [
                "budget_operation_counters.period_start",
                "budget_operation_counters.operation_id",
                "budget_operation_counters.counter_key",
            ],
            ondelete="CASCADE",
        ),
        sa.UniqueConstraint("period_start", "operation_id", "counter_key", "event_kind"),
        sa.Index(
            "budget_counter_events_watermark_idx",
            "period_start",
            "counter_key",
            "counter_generation",
            "settlement_sequence",
        ),
        postgresql_partition_by="RANGE (period_start)",
    )
    # Partitioned rebuildable daily reporting projection.
    sa.Table(
        "usage_daily_rollups",
        metadata,
        sa.Column("usage_day", sa.Date, primary_key=True),
        sa.Column("rollup_schema", sa.Text, primary_key=True),
        sa.Column("lineage_key", sa.Text, sa.ForeignKey("budget_reporting_lineages.lineage_key"), primary_key=True),
        sa.Column("subject_key", sa.Text, sa.ForeignKey("budget_subjects.subject_key"), primary_key=True),
        sa.Column("attribution_subject_key", sa.Text, sa.ForeignKey("budget_subjects.subject_key"), primary_key=True),
        sa.Column(
            "dimension_set_key", sa.Text, sa.ForeignKey("budget_dimension_sets.dimension_set_key"), primary_key=True
        ),
        sa.Column("total_cost_usd", sa.Numeric(), nullable=False, server_default=sa.text("0")),
        sa.Column("embedding_cost_usd", sa.Numeric(), nullable=False, server_default=sa.text("0")),
        sa.Column("input_tokens", sa.BigInteger, nullable=False, server_default=sa.text("0")),
        sa.Column("output_tokens", sa.BigInteger, nullable=False, server_default=sa.text("0")),
        sa.Column("cached_tokens", sa.BigInteger, nullable=False, server_default=sa.text("0")),
        sa.Column("cache_write_tokens", sa.BigInteger, nullable=False, server_default=sa.text("0")),
        sa.Column("reasoning_tokens", sa.BigInteger, nullable=False, server_default=sa.text("0")),
        sa.Column("request_count", sa.BigInteger, nullable=False, server_default=sa.text("0")),
        sa.Column("source_event_count", sa.BigInteger, nullable=False, server_default=sa.text("0")),
        sa.Column("source_cost_digest", sa.Text, nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint(
            "total_cost_usd >= 0 AND embedding_cost_usd >= 0 AND input_tokens >= 0 AND output_tokens >= 0 "
            "AND cached_tokens >= 0 AND cache_write_tokens >= 0 AND reasoning_tokens >= 0 AND request_count "
            ">= 0 AND source_event_count >= 0 AND (source_cost_digest IS NULL OR length(source_cost_digest) "
            "= 64)",
            name="usage_daily_rollups_values_check",
        ),
        sa.Index(
            "usage_daily_rollups_subject_day_idx",
            "subject_key",
            "usage_day",
            "rollup_schema",
            "attribution_subject_key",
        ),
        sa.Index(
            "usage_daily_rollups_attribution_day_idx",
            "attribution_subject_key",
            "usage_day",
            "rollup_schema",
            "lineage_key",
        ),
        postgresql_partition_by="RANGE (usage_day)",
    )
    # Idempotency marker for one event-to-rollup projection.
    sa.Table(
        "usage_rollup_events",
        metadata,
        sa.Column("usage_day", sa.Date, primary_key=True),
        sa.Column("usage_event_key", sa.Text, primary_key=True),
        sa.Column("rollup_schema", sa.Text, primary_key=True),
        sa.Column("dimension_set_key", sa.Text, primary_key=True),
        sa.Column("applied_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        postgresql_partition_by="RANGE (usage_day)",
    )


def _declare_retired_usage_archives(metadata: sa.MetaData) -> None:
    """``RETIRED_TABLES``: 0230 evidence archives of the legacy usage outbox and estimate conflicts."""
    # Historical receipts excluded from accounting by migration 0230, not replayable jobs.
    sa.Table(
        "legacy_usage_outbox_archive",
        metadata,
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("archived_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("source_row", postgresql.JSONB, nullable=False),
    )
    # Fixed historical synthetic-estimate conflicts; evidence only, never replayed.
    sa.Table(
        "legacy_estimate_conflict_archive",
        metadata,
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("archived_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("source_row", postgresql.JSONB, nullable=False),
        sa.Column("durable_row", postgresql.JSONB, nullable=False),
    )
