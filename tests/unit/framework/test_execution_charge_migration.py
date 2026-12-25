"""Structural safety contracts for exact execution-charge persistence."""

from __future__ import annotations

from contextlib import contextmanager
import importlib
from typing import Any

import pytest

from agentflow_core._migration_imports import migration_imports


class _Result:
    def __init__(
        self,
        *,
        scalar: bool | None = None,
        row: dict[str, Any] | None = None,
        rows: list[tuple[Any, ...]] | None = None,
    ) -> None:
        self._scalar = scalar
        self._row = row
        self._rows = rows

    def scalar_one(self) -> bool:
        assert self._scalar is not None
        return self._scalar

    def mappings(self) -> _Result:
        return self

    def one(self) -> dict[str, Any]:
        assert self._row is not None
        return self._row

    def all(self) -> list[tuple[Any, ...]]:
        assert self._rows is not None
        return self._rows


_POLICY_ROW = {"policy_id": "default", "active_version": 3, "policy_digest": "d" * 64}


class _Connection:
    def __init__(
        self,
        *,
        has_charge_evidence: bool,
        historical_usage_events: int = 0,
        queued_usage_writes: int = 0,
        legacy_identity_pairs: list[tuple[str, str | None]] | None = None,
    ) -> None:
        self.has_charge_evidence = has_charge_evidence
        self.historical_usage_events = historical_usage_events
        self.queued_usage_writes = queued_usage_writes
        self.legacy_identity_pairs = legacy_identity_pairs or []
        self.executed_sql: list[str] = []

    def execute(self, statement: object, parameters: dict[str, Any] | None = None) -> _Result:
        sql = str(statement)
        self.executed_sql.append(sql)
        if "SELECT DISTINCT tenant_name, user_id" in sql:
            return _Result(rows=list(self.legacy_identity_pairs))
        if "budget_policy_active" in sql:
            return _Result(row=dict(_POLICY_ROW))
        if "historical_usage_events" in sql:
            return _Result(
                row={
                    "historical_usage_events": self.historical_usage_events,
                    "queued_usage_writes": self.queued_usage_writes,
                }
            )
        return _Result(scalar=self.has_charge_evidence)


class _Op:
    def __init__(
        self,
        *,
        has_charge_evidence: bool,
        historical_usage_events: int = 0,
        queued_usage_writes: int = 0,
        legacy_identity_pairs: list[tuple[str, str | None]] | None = None,
    ) -> None:
        self.connection = _Connection(
            has_charge_evidence=has_charge_evidence,
            historical_usage_events=historical_usage_events,
            queued_usage_writes=queued_usage_writes,
            legacy_identity_pairs=legacy_identity_pairs,
        )
        self.destructive_calls: list[str] = []
        self.added_columns: list[tuple[str, Any]] = []
        self.executed_sql: list[str] = []
        self.altered_columns: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
        self.constraints: list[tuple[str, str, str, dict[str, Any]]] = []
        self.in_autocommit = False
        self.validation_autocommit: list[bool] = []

    def get_bind(self) -> _Connection:
        return self.connection

    def get_context(self) -> _Op:
        return self

    @contextmanager
    def autocommit_block(self):
        self.in_autocommit = True
        try:
            yield
        finally:
            self.in_autocommit = False

    def drop_constraint(self, *_args: Any, **_kwargs: Any) -> None:
        self.destructive_calls.append("drop_constraint")

    def drop_column(self, *_args: Any, **_kwargs: Any) -> None:
        self.destructive_calls.append("drop_column")

    def add_column(self, table_name: str, column: Any) -> None:
        self.added_columns.append((table_name, column))

    def execute(self, statement: object) -> None:
        sql = str(statement)
        self.executed_sql.append(sql)
        if "VALIDATE CONSTRAINT" in sql:
            self.validation_autocommit.append(self.in_autocommit)

    def alter_column(self, *args: Any, **kwargs: Any) -> None:
        self.altered_columns.append((args, kwargs))

    def create_check_constraint(self, name: str, table_name: str, condition: str, **kwargs: Any) -> None:
        self.constraints.append((name, table_name, condition, kwargs))

    def create_table(self, *_args: Any, **_kwargs: Any) -> None:
        return None

    def create_index(self, *_args: Any, **_kwargs: Any) -> None:
        return None


def _migration() -> Any:
    return importlib.reload(importlib.import_module("agentflow_core.migrations.versions.0212_execution_charges"))


def test_downgrade_refuses_to_delete_exact_charge_evidence_before_schema_changes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    migration = _migration()
    fake_op = _Op(has_charge_evidence=True)
    monkeypatch.setattr(migration, "op", fake_op)

    with pytest.raises(RuntimeError, match="exact execution-charge evidence"):
        migration.downgrade()

    assert fake_op.destructive_calls == []


def test_downgrade_allows_legacy_database_with_no_charge_envelope(monkeypatch: pytest.MonkeyPatch) -> None:
    migration = _migration()
    fake_op = _Op(has_charge_evidence=False)
    monkeypatch.setattr(migration, "op", fake_op)

    migration.downgrade()

    assert fake_op.destructive_calls == ["drop_constraint", *("drop_column" for _column in migration._COLUMNS)]
    assert fake_op.executed_sql[:2] == [
        "LOCK TABLE llm_usage_events IN SHARE ROW EXCLUSIVE MODE",
        "LOCK TABLE persistence_outbox IN SHARE ROW EXCLUSIVE MODE",
    ]
    assert "persistence_outbox" in fake_op.connection.executed_sql[0]
    assert "accounting_contract_version' = '1'" in fake_op.connection.executed_sql[0]
    assert any("DROP TRIGGER" in sql for sql in fake_op.executed_sql)
    assert any("DROP FUNCTION" in sql for sql in fake_op.executed_sql)


def test_upgrade_refuses_to_strand_queued_usage_writes_before_any_schema_change(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    migration = _migration()
    fake_op = _Op(
        has_charge_evidence=False,
        queued_usage_writes=3,
    )
    monkeypatch.setattr(migration, "op", fake_op)

    with pytest.raises(
        RuntimeError,
        match=r"3 queued usage write\(s\) still require pre-cutover drain",
    ):
        migration.upgrade()

    assert fake_op.added_columns == []
    assert fake_op.constraints == []
    assert fake_op.executed_sql == [
        "LOCK TABLE llm_usage_events IN SHARE ROW EXCLUSIVE MODE",
        "LOCK TABLE persistence_outbox IN SHARE ROW EXCLUSIVE MODE",
    ]


def test_upgrade_backfills_stranded_legacy_usage_instead_of_refusing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    migration = _migration()
    fake_op = _Op(
        has_charge_evidence=False,
        legacy_identity_pairs=[("acme", "auth0|user-1"), ("acme", None)],
    )
    monkeypatch.setattr(migration, "op", fake_op)

    migration.upgrade()

    backfill_sql = fake_op.connection.executed_sql
    subjects_insert = next(sql for sql in backfill_sql if "INSERT INTO budget_subjects" in sql)
    assert "ON CONFLICT (subject_key) DO NOTHING" in subjects_insert
    lineage_insert = next(sql for sql in backfill_sql if "INSERT INTO budget_reporting_lineages" in sql)
    assert "ON CONFLICT (lineage_key) DO NOTHING" in lineage_insert
    stamp = next(sql for sql in backfill_sql if "UPDATE llm_usage_events" in sql)
    # One set-based statement over the distinct identity pairs, null-safe on
    # user_id, touching only rows the cutover would otherwise refuse.
    assert "event.user_id IS NOT DISTINCT FROM identity.user_id" in stamp
    assert "WHERE event.budget_subject_key IS NULL" in stamp
    assert "date_trunc('month', event.created_at AT TIME ZONE 'UTC')::date" in stamp
    capture = next(sql for sql in backfill_sql if "UPDATE budget_legacy_capture" in sql)
    assert "processed_at IS NULL" in capture
    # The cutover proceeded: columns and the envelope constraint were installed.
    assert fake_op.added_columns
    assert fake_op.constraints


def test_frozen_legacy_identity_matches_the_framework_derivation() -> None:
    """The migration freezes its identity derivation; this is the drift tripwire.

    Subject and lineage keys must stay stable, and the current reader must
    understand the frozen snapshot without rewriting historical evidence.
    """
    from agentflow_core.budget.identity import canonical_budget_subject_key, canonical_reporting_lineage_key
    from agentflow_core.plugins.budget_context import BudgetContext, BudgetGuardrailIdentity, BudgetSubject

    migration = _migration()

    for user_id in ("auth0|user-1", None):
        subject = BudgetSubject(provider="default", subjectType="tenant", subjectId="acme")
        context = BudgetContext(
            provider="default",
            primarySubject=subject,
            guardrailIdentity=(
                BudgetGuardrailIdentity.resolved(subject, source_version="legacy-event-v1", user_id=user_id)
                if user_id
                else None
            ),
        )
        assert migration._legacy_subject_key("acme") == canonical_budget_subject_key(context)
        assert migration._legacy_lineage_key() == canonical_reporting_lineage_key(context)
        document = migration._legacy_context_document("acme", user_id)
        # 0212 predates the explicit funder/actor wire contract. Keep its
        # persisted shape frozen while proving semantic reader compatibility.
        expected_document = context.model_dump(mode="json", by_alias=True)
        expected_document["primarySubject"] = expected_document.pop("funderSubject")
        assert expected_document.pop("actorSubject") is None
        assert document == expected_document
        assert BudgetContext.model_validate(document) == context


def test_upgrade_leaves_historical_rows_untouched_and_fences_every_new_write(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    migration = _migration()
    fake_op = _Op(has_charge_evidence=False)
    monkeypatch.setattr(migration, "op", fake_op)

    migration.upgrade()

    version_column = next(
        column for _table, column in fake_op.added_columns if column.name == "accounting_contract_version"
    )
    assert version_column.server_default is None
    assert fake_op.altered_columns == []
    drain_check = next(sql for sql in fake_op.connection.executed_sql if "queued_usage_writes" in sql)
    assert "budget_subject_key IS NULL" in drain_check
    assert "handler = 'record_llm_usage'" in drain_check
    assert any("CREATE FUNCTION" in sql for sql in fake_op.executed_sql)
    assert any("CREATE TRIGGER" in sql for sql in fake_op.executed_sql)
    _, _, _, constraint_options = fake_op.constraints[0]
    assert constraint_options == {"postgresql_not_valid": True}
    assert fake_op.validation_autocommit == []


def test_migration_constraint_fences_legacy_and_current_success_contracts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    migration = _migration()
    fake_op = _Op(has_charge_evidence=False)
    monkeypatch.setattr(migration, "op", fake_op)

    migration.upgrade()

    name, table_name, sql, options = fake_op.constraints[0]
    assert name == "llm_usage_events_execution_charge_envelope_check"
    assert table_name == "llm_usage_events"
    assert options == {"postgresql_not_valid": True}

    for required_fragment in (
        "COALESCE",
        "accounting_contract_version = 1",
        "usage_event_digest ~ '^[0-9a-f]{64}$'",
        "success IS FALSE",
        "charge_source_reference IS NOT NULL",
        "installation_id IS NOT NULL",
        "billing_scope_id IS NOT NULL",
        "credential_version_id IS NOT NULL",
        "rate_card_id = charge_source_reference",
        "charge_source IN ('rate_card', 'provider_receipt', 'estimated_ceiling')",
        "charge_source IN ('rate_card', 'estimated_ceiling')",
        "charge_source IN ('provider_receipt', 'estimated_ceiling')",
        "input_cost_usd + output_cost_usd + cached_cost_usd + cache_write_cost_usd",
        "total_cost_usd = 0",
    ):
        assert required_fragment in sql
    assert "accounting_contract_version IS NULL" not in sql
    assert "accounting_contract_version = 0" not in sql
    # Spend is gated on evidence, never on outcome: only the zero-cost branch
    # is success-gated, so a paid-but-failed execution stays recordable.
    assert "success IS TRUE" not in sql
    assert sql.count("success IS FALSE") == 1


@migration_imports()
def test_runtime_schema_metadata_matches_current_charge_constraint() -> None:
    from sqlalchemy import CheckConstraint

    from agentflow_core.database.migration_models import LLMUsageEvent

    version_column = LLMUsageEvent.__table__.c.accounting_contract_version
    assert version_column.server_default is None
    model_constraint = next(
        constraint
        for constraint in LLMUsageEvent.__table__.constraints
        if isinstance(constraint, CheckConstraint)
        and constraint.name == "llm_usage_events_execution_charge_envelope_check"
    )
    migration_constraint = importlib.import_module(
        "agentflow_core.migrations.versions.0240_optional_installation"
    ).charge_constraint()

    def normalize(value: object) -> str:
        return "".join(str(value).split())

    assert normalize(model_constraint.sqltext) == normalize(migration_constraint)


def test_0215_scopes_timeouts_and_installs_adjustment_invariants(monkeypatch: pytest.MonkeyPatch) -> None:
    migration = importlib.reload(
        importlib.import_module("agentflow_core.migrations.versions.0215_attempt_price_snapshots")
    )
    fake_op = _Op(has_charge_evidence=False)
    monkeypatch.setattr(migration, "op", fake_op)

    migration.upgrade()

    assert fake_op.executed_sql[:2] == [
        "SET LOCAL lock_timeout = '5s'",
        "SET LOCAL statement_timeout = '5min'",
    ]
    assert fake_op.executed_sql[-2:] == [
        "SET LOCAL lock_timeout = DEFAULT",
        "SET LOCAL statement_timeout = DEFAULT",
    ]
    assert fake_op.constraints == [
        (
            "llm_usage_events_execution_charge_envelope_check",
            "llm_usage_events",
            migration._CHARGE_CONSTRAINT,
            {"postgresql_not_valid": True},
        )
    ]
