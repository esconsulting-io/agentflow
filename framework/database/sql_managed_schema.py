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
    CATALOG_ORIGIN_RESOURCE_KIND_VALUES,
    FUNDER_DELIVERY_TRANSITION_PHASE_VALUES,
    in_check,
)

# Tables awaiting their DROP migration. Migration 0505 dropped the 20 that CQ-011 retired.
RETIRED_TABLES: dict[str, str] = {}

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
    _declare_historical_exposure_tables(metadata)
    _declare_retained_evidence_tables(metadata)
    _declare_retained_usage_archives(metadata)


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


def _declare_historical_exposure_tables(metadata: sa.MetaData) -> None:
    """Historical exposure exclusions and holds."""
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
    """``RETAINED_EVIDENCE_TABLES``: the 0236 rejected-admission usage archive."""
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


def _declare_retained_usage_archives(metadata: sa.MetaData) -> None:
    """``RETAINED_EVIDENCE_TABLES``: 0230 archives of the legacy usage outbox and estimate conflicts."""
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
