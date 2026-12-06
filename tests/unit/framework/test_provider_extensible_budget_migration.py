"""Structural contracts for the unshipped canonical budget migration."""

from __future__ import annotations

import contextlib
import importlib

import pytest


class _FakeOp:
    def __init__(self) -> None:
        self.statements: list[str] = []

    def execute(self, statement: object) -> None:
        self.statements.append(str(statement))

    def get_context(self) -> _FakeOp:
        return self

    @contextlib.contextmanager
    def autocommit_block(self):
        yield


def _upgrade_sql(revision: str = "0195_provider_extensible_budgets") -> tuple[object, str]:
    module = importlib.reload(importlib.import_module(f"migrations.versions.{revision}"))
    fake_op = _FakeOp()
    original_op = module.op
    module.op = fake_op  # type: ignore[attr-defined]
    try:
        module.upgrade()
    finally:
        module.op = original_op  # type: ignore[attr-defined]
    return module, "\n".join(fake_op.statements)


def test_budget_migration_follows_live_head_and_is_forward_only() -> None:
    module, _sql = _upgrade_sql()
    indexes_module, _indexes_sql = _upgrade_sql("0196_budget_ledger_indexes")

    assert module.revision == "0195_provider_extensible_budgets"
    # Budget stacks behind MCP and the scope waterfall in the merged chain.
    assert module.down_revision == "0194_managed_wiki_pages"
    assert indexes_module.revision == "0196_budget_ledger_indexes"
    assert indexes_module.down_revision == module.revision
    with pytest.raises(RuntimeError, match="forward-only"):
        module.downgrade()
    with pytest.raises(RuntimeError, match="forward-only"):
        indexes_module.downgrade()


def test_budget_hot_schema_uses_tenant_database_as_shard_and_redis_escrow() -> None:
    _module, sql = _upgrade_sql()

    assert "CREATE TABLE budget_monthly_balances" in sql
    assert "CREATE TABLE budget_redis_state" in sql
    assert "CREATE TABLE budget_projection_cursors" in sql
    assert "CREATE TABLE budget_capacity_grants" in sql
    assert "counter_generation BIGINT" in sql
    assert "redis_recovery_generation BIGINT" in sql
    assert "published_redis_epoch BIGINT" in sql
    assert "redis_epoch BIGINT" in sql
    assert "settlement_watermark BIGINT" in sql
    assert "outstanding_granted_usd NUMERIC(20, 8)" in sql
    assert "unsettled_reserved_usd NUMERIC(20, 8)" in sql
    assert "retained_recovery_usd NUMERIC(20, 8)" in sql
    assert "redis_capacity_returned BOOLEAN NOT NULL DEFAULT FALSE" in sql
    assert "expires_at TIMESTAMPTZ NOT NULL" in sql
    assert "refill_id UUID NOT NULL" in sql
    assert "budget_capacity_grants_refill_unique" in sql
    assert "grant_sequence_watermark >= 0" in sql
    assert "tenant_shard_key TEXT NOT NULL" in sql
    assert "tenant_id" not in sql
    assert "FOR UPDATE" not in sql
    assert "UPDATE budget_monthly_balances" not in sql
    assert "ADD COLUMN lock_version BIGINT NOT NULL DEFAULT 1" in sql
    assert "scoped_config_overrides_lock_version_check" in sql


def test_budget_append_relations_are_period_partitioned_with_composite_keys() -> None:
    _module, sql = _upgrade_sql()

    for table, period_column in (
        ("budget_capacity_grants", "period_start"),
        ("budget_operations", "period_start"),
        ("budget_operation_counters", "period_start"),
        ("budget_counter_events", "period_start"),
        ("usage_daily_rollups", "usage_day"),
        ("usage_rollup_events", "usage_day"),
    ):
        assert f"CREATE TABLE {table}" in sql
        assert f"PARTITION BY RANGE ({period_column})" in sql
    assert "PRIMARY KEY (period_start, operation_id)" in sql
    assert "PRIMARY KEY (period_start, operation_id, counter_key)" in sql
    assert "FOREIGN KEY (period_start, operation_id, counter_key)" in sql
    assert "CREATE DEFAULT PARTITION" not in sql
    assert "ensure_budget_period_partitions" in sql
    assert "INTERVAL '1 month'" in sql


def test_budget_migration_keeps_json_as_audit_evidence_not_hot_predicates() -> None:
    _module, sql = _upgrade_sql()
    _indexes_module, indexes_sql = _upgrade_sql("0196_budget_ledger_indexes")

    assert "budget_context_snapshot JSONB" in sql
    assert "budget_reporting_lineage JSONB" in sql
    assert "budget_dimension_set_members" in sql
    assert "budget_reporting_lineage_members" in sql
    assert "->>" not in sql
    assert "jsonb_extract" not in sql
    assert "llm_usage_events_subject_cursor_idx" in indexes_sql
    assert "llm_usage_events_attribution_cursor_idx" in indexes_sql
    assert "llm_usage_events_resolved_model_cursor_idx" in indexes_sql
    assert "persistence_outbox_budget_recovery_idx" in indexes_sql
    assert "llm_usage_events_budget_operation_idx" in indexes_sql
    assert "handler = 'record_llm_usage'" in indexes_sql
    assert "usage_daily_rollups_attribution_day_idx" in sql


def test_budget_concurrent_indexes_drop_named_remnants_before_rebuild() -> None:
    _module, sql = _upgrade_sql("0196_budget_ledger_indexes")

    for index_name in (
        "llm_usage_events_user_created_idx",
        "llm_usage_events_agent_created_idx",
        "llm_usage_events_event_key_idx",
        "llm_usage_events_admin_cursor_idx",
        "llm_usage_events_subject_cursor_idx",
        "llm_usage_events_attribution_cursor_idx",
        "llm_usage_events_resolved_model_cursor_idx",
        "llm_usage_events_budget_operation_idx",
        "llm_usage_events_provider_model_cursor_idx",
        "llm_usage_events_provider_cursor_idx",
        "llm_usage_events_model_cursor_idx",
        "llm_usage_events_created_brin_idx",
        "llm_usage_events_budget_activation_idx",
        "persistence_outbox_budget_recovery_idx",
        "persistence_outbox_usage_pending_idx",
        "persistence_outbox_budget_activation_idx",
    ):
        drop = f"DROP INDEX CONCURRENTLY IF EXISTS {index_name}"
        create = f"INDEX CONCURRENTLY {index_name}"
        assert drop in sql
        assert create in sql
        assert sql.index(drop) < sql.index(create)


def test_budget_migration_installs_staged_activation_without_rewriting_history() -> None:
    _module, sql = _upgrade_sql()

    assert "CREATE TABLE budget_legacy_capture" in sql
    assert "'schema_ready', 'capture_ready', 'backfilling', 'catching_up'" in sql
    assert "'validating', 'cutover_fenced', 'active', 'failed'" in sql
    assert "compatible_writer_generation" in sql
    assert "reconciliation_digest" in sql
    assert "CREATE OR REPLACE FUNCTION capture_legacy_budget_write()" in sql
    assert "llm_usage_events_budget_capture" in sql
    assert "persistence_outbox_budget_capture" in sql
    assert "schema_state IN ('cutover_fenced', 'active')" in sql
    assert "legacy budget write rejected after canonical activation" in sql
    assert "UPDATE llm_usage_events" not in sql
    assert "UPDATE persistence_outbox" not in sql
    assert "budget_subject_type = 'account'" not in sql
    assert "budget_subject_type = 'hq'" not in sql


def test_budget_orm_contract_matches_partition_and_tenant_local_keys() -> None:
    from framework.database.migration_models import (
        BudgetCapacityGrant,
        BudgetCounterEvent,
        BudgetMonthlyBalance,
        BudgetOperation,
        BudgetOperationCounter,
        BudgetProjectionCursor,
        LLMUsageEvent,
        PersistenceOutbox,
        UsageDailyRollup,
    )

    balance = BudgetMonthlyBalance.__table__
    assert set(balance.primary_key.columns) == {balance.c.period_start, balance.c.counter_key}
    assert "tenant_id" not in balance.c
    assert {
        "counter_generation",
        "redis_recovery_generation",
        "published_redis_epoch",
        "settlement_watermark",
        "unsettled_reserved_usd",
        "outstanding_granted_usd",
        "retained_recovery_usd",
        "over_limit",
    } <= set(balance.c.keys())

    for table in (
        BudgetCapacityGrant.__table__,
        BudgetOperation.__table__,
        BudgetOperationCounter.__table__,
        BudgetCounterEvent.__table__,
    ):
        assert table.dialect_options["postgresql"]["partition_by"] == "RANGE (period_start)"
        assert "tenant_id" not in table.c
    assert UsageDailyRollup.__table__.dialect_options["postgresql"]["partition_by"] == "RANGE (usage_day)"

    operation = BudgetOperation.__table__
    assert {"tenant_shard_key", "policy_digest", "redis_epoch", "outcome_certainty"} <= set(operation.c.keys())
    recovery_index = next(index for index in operation.indexes if index.name == "budget_operations_recovery_idx")
    assert "planned" in str(recovery_index.dialect_options["postgresql"]["where"])

    grant = BudgetCapacityGrant.__table__
    grant_recovery_index = next(index for index in grant.indexes if index.name == "budget_capacity_grants_recovery_idx")
    assert tuple(column.name for column in grant_recovery_index.columns) == (
        "period_start",
        "state",
        "expires_at",
        "grant_id",
    )
    assert "redis_capacity_returned" in BudgetCounterEvent.__table__.c
    assert set(BudgetProjectionCursor.__table__.c.keys()) == {
        "projection_name",
        "cursor_created_at",
        "cursor_event_id",
        "version",
        "updated_at",
    }

    usage_indexes = {
        index.name: tuple(column.name for column in index.columns) for index in LLMUsageEvent.__table__.indexes
    }
    assert usage_indexes["llm_usage_events_subject_cursor_idx"] == ("budget_subject_key", "created_at", "id")
    assert usage_indexes["llm_usage_events_resolved_model_cursor_idx"] == (
        "resolved_model_name",
        "created_at",
        "id",
    )
    assert usage_indexes["llm_usage_events_budget_operation_idx"] == (
        "budget_period_start",
        "budget_operation_id",
    )
    assert any(
        constraint.name == "llm_usage_events_budget_operation_fkey"
        for constraint in LLMUsageEvent.__table__.foreign_key_constraints
    )
    tenant_leading = {name for name, columns in usage_indexes.items() if columns and columns[0] == "tenant_name"}
    # Legacy admission still filters by tenant and month, and 0450's reporting
    # indexes cover tenant/date-range reads; no other index leads with tenant.
    assert tenant_leading == {
        "llm_usage_events_legacy_month_idx",
        "idx_llm_usage_reporting",
        "idx_llm_usage_embedding_events",
    }
    assert usage_indexes["llm_usage_events_attempt_idx"] == ("provider_attempt_id",)

    outbox_indexes = {
        index.name: tuple(column.name for column in index.columns) for index in PersistenceOutbox.__table__.indexes
    }
    assert outbox_indexes["persistence_outbox_usage_pending_idx"] == (
        "usage_created_at",
        "usage_user_id",
    )


def test_0199_unfences_legacy_writes_without_queueing_for_locks() -> None:
    """A fresh tenant is set to 'active' at 0195, so the fence must be dropped.

    Without this the restored legacy writer is rejected on its first request in
    every newly provisioned tenant. The behavioural proof is in
    ``tests/integration/test_budget_revert_lifecycle_postgres.py``; this pins the
    properties that make the migration safe to run against a live database.
    """

    import importlib.util
    from pathlib import Path

    path = Path("migrations/versions/0199_retire_budget_capture_fence.py")
    source = path.read_text(encoding="utf-8")
    spec = importlib.util.spec_from_file_location("revision_0199", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    # Both capture triggers go, or an active tenant stays fenced.
    for trigger in ("llm_usage_events_budget_capture", "persistence_outbox_budget_capture"):
        assert trigger in source

    # DDL on hot tables must yield rather than queue: an ACCESS EXCLUSIVE request
    # waiting without a bound blocks every reader behind it, which is what turned
    # 0198 into a multi-minute stall.
    assert "NOWAIT" in source
    assert module._MAX_LOCK_ATTEMPTS > 1

    # Both locks are taken inside one savepoint. Locks live for the whole
    # transaction, not the savepoint that took them, so dropping the triggers in
    # separate savepoints would hold the first table's ACCESS EXCLUSIVE for every
    # retry against the second.
    assert source.count("begin_nested") == 1
    assert len(module._CAPTURE_TRIGGERS) == 2

    # Deactivate, never delete: deletion discards run history.
    assert "UPDATE scheduled_jobs" in source
    assert "SET active = false" in source
    assert "DELETE FROM scheduled_jobs" not in source

    assert set(module.RETIRED_JOB_TYPES) == {
        "budget_period_partitions",
        "budget_schema_activation",
        "budget_usage_rollup",
        "budget_counter_reconciliation",
        "budget_redis_recovery",
    }
