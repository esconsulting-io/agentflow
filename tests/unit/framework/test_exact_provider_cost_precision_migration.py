"""Structural contracts for the exact provider-cost precision migration."""

from __future__ import annotations

import contextlib
import importlib

import pytest


class _Result:
    def __init__(self, *, scalar: object = False, mapping: dict[str, object] | None = None) -> None:
        self._scalar = scalar
        self._mapping = mapping

    def scalar_one(self) -> object:
        return self._scalar

    def mappings(self) -> _Result:
        return self

    def one_or_none(self) -> dict[str, object] | None:
        return self._mapping


class _FakeConnection:
    def __init__(self, index_state: dict[str, object] | None = None) -> None:
        self.index_state = index_state

    def execute(self, statement: object, parameters: object = None) -> _Result:
        del parameters
        if "FROM pg_index AS index_metadata" in str(statement):
            return _Result(mapping=self.index_state)
        return _Result()


class _FakeOp:
    def __init__(self, *, index_state: dict[str, object] | None = None) -> None:
        self.alterations: list[tuple[tuple[object, ...], dict[str, object]]] = []
        self.executions: list[tuple[str, bool]] = []
        self.in_autocommit = False
        self.connection = _FakeConnection(index_state)

    def alter_column(self, *args: object, **kwargs: object) -> None:
        self.alterations.append((args, kwargs))

    def execute(self, statement: object) -> None:
        self.executions.append((str(statement), self.in_autocommit))

    def get_context(self) -> _FakeOp:
        return self

    def get_bind(self) -> _FakeConnection:
        return self.connection

    @contextlib.contextmanager
    def autocommit_block(self):
        assert not self.in_autocommit
        self.in_autocommit = True
        try:
            yield
        finally:
            self.in_autocommit = False


def _run_migration(
    direction: str,
    *,
    index_state: dict[str, object] | None = None,
) -> list[tuple[str, bool]]:
    migration = importlib.reload(
        importlib.import_module("agentflow_core.migrations.versions.0211_exact_provider_cost_precision")
    )
    fake_op = _FakeOp(index_state=index_state)
    original_op = migration.op
    migration.op = fake_op  # type: ignore[attr-defined]
    try:
        getattr(migration, direction)()
    finally:
        migration.op = original_op  # type: ignore[attr-defined]
    return fake_op.executions


def _exact_index_state(**overrides: object) -> dict[str, object]:
    state: dict[str, object] = {
        "table_name": "batch_jobs",
        "access_method": "btree",
        "is_valid": True,
        "is_ready": True,
        "is_unique": True,
        "nulls_not_distinct": False,
        "key_attribute_count": 2,
        "attribute_count": 2,
        "first_key_definition": "((metadata -> 'provider_batch'::text) ->> 'provider'::text)",
        "second_key_definition": "((metadata -> 'provider_batch'::text) ->> 'provider_batch_id'::text)",
        "predicate_definition": (
            "(((metadata -> 'provider_batch'::text) ->> 'provider'::text) IS NOT NULL) "
            "AND (((metadata -> 'provider_batch'::text) ->> 'provider_batch_id'::text) IS NOT NULL)"
        ),
    }
    state.update(overrides)
    return state


def test_batch_identity_index_is_created_and_dropped_concurrently() -> None:
    upgrade_executions = _run_migration("upgrade")
    downgrade_executions = _run_migration("downgrade")

    create_sql, create_autocommit = next(
        execution for execution in upgrade_executions if "CREATE UNIQUE INDEX" in execution[0]
    )
    drop_sql, drop_autocommit = next(execution for execution in downgrade_executions if "DROP INDEX" in execution[0])

    assert "CREATE UNIQUE INDEX CONCURRENTLY uq_batch_jobs_provider_batch_identity" in create_sql
    assert create_autocommit is True
    assert "DROP INDEX CONCURRENTLY uq_batch_jobs_provider_batch_identity" in drop_sql
    assert drop_autocommit is True


def test_upgrade_skips_only_an_exact_valid_ready_index() -> None:
    executions = _run_migration("upgrade", index_state=_exact_index_state())

    assert all("INDEX CONCURRENTLY" not in sql for sql, _autocommit in executions)


@pytest.mark.parametrize(
    "index_state",
    [
        _exact_index_state(is_valid=False),
        _exact_index_state(is_ready=False),
        _exact_index_state(nulls_not_distinct=True),
        _exact_index_state(second_key_definition="metadata ->> 'wrong_key'"),
        _exact_index_state(table_name="wrong_table"),
    ],
    ids=["invalid", "not-ready", "wrong-null-semantics", "wrong-definition", "wrong-table"],
)
def test_upgrade_replaces_any_non_exact_existing_index(index_state: dict[str, object]) -> None:
    executions = _run_migration("upgrade", index_state=index_state)
    concurrent_sql = [sql for sql, autocommit in executions if autocommit and "INDEX CONCURRENTLY" in sql]

    assert concurrent_sql[0] == "DROP INDEX CONCURRENTLY IF EXISTS uq_batch_jobs_provider_batch_identity"
    assert "CREATE UNIQUE INDEX CONCURRENTLY uq_batch_jobs_provider_batch_identity" in concurrent_sql[1]


def test_duplicate_batch_identity_preflight_runs_before_every_upgrade_mutation() -> None:
    migration = importlib.reload(
        importlib.import_module("agentflow_core.migrations.versions.0211_exact_provider_cost_precision")
    )
    fake_op = _FakeOp()

    class _DuplicateResult:
        def scalar_one(self) -> int:
            return 2

    class _DuplicateConnection:
        def execute(self, statement: object, parameters: object = None) -> _DuplicateResult:
            del parameters
            sql = str(statement)
            assert "provider' IS NOT NULL" in sql
            assert "provider_batch_id' IS NOT NULL" in sql
            assert "GROUP BY" in sql
            assert "HAVING COUNT(*) > 1" in sql
            return _DuplicateResult()

    fake_op.get_bind = lambda: _DuplicateConnection()  # type: ignore[method-assign]
    original_op = migration.op
    migration.op = fake_op  # type: ignore[attr-defined]
    try:
        with pytest.raises(
            RuntimeError,
            match="2 duplicate non-null provider-batch identities",
        ):
            migration.upgrade()
    finally:
        migration.op = original_op  # type: ignore[attr-defined]

    assert fake_op.alterations == []
    assert fake_op.executions == []


def test_incompatible_downgrade_preserves_batch_identity_index() -> None:
    migration = importlib.reload(
        importlib.import_module("agentflow_core.migrations.versions.0211_exact_provider_cost_precision")
    )
    fake_op = _FakeOp()

    class _IncompatibleResult:
        def scalar_one(self) -> bool:
            return True

    class _IncompatibleConnection:
        def execute(self, statement: object, parameters: object = None) -> _IncompatibleResult:
            del statement, parameters
            return _IncompatibleResult()

    fake_op.get_bind = lambda: _IncompatibleConnection()  # type: ignore[method-assign]
    original_op = migration.op
    migration.op = fake_op  # type: ignore[attr-defined]
    try:
        with pytest.raises(RuntimeError, match="cannot round-trip exactly"):
            migration.downgrade()
    finally:
        migration.op = original_op  # type: ignore[attr-defined]

    assert all("DROP INDEX" not in sql for sql, _autocommit in fake_op.executions)


def _alterations(direction: str) -> list[tuple[tuple[object, ...], dict[str, object]]]:
    migration = importlib.reload(
        importlib.import_module("agentflow_core.migrations.versions.0211_exact_provider_cost_precision")
    )
    fake_op = _FakeOp()
    original_op = migration.op
    migration.op = fake_op  # type: ignore[attr-defined]
    try:
        getattr(migration, direction)()
    finally:
        migration.op = original_op  # type: ignore[attr-defined]
    return fake_op.alterations


def test_the_month_spend_counter_is_widened_with_the_ledger_it_copies() -> None:
    """A narrow counter would silently round the exact costs this revision preserves.

    ``tenant_month_spend.total_cost_usd`` is written by the AFTER INSERT
    trigger from revision 0208, copying ``llm_usage_events.total_cost_usd``
    straight across with no cast of its own. Widening the ledger to
    unconstrained NUMERIC while leaving the counter at NUMERIC(20, 8) makes
    PostgreSQL round every cost carrying more than 8 decimal places on its way
    into the counter -- no error, and only for the exact-receipt rows this
    revision exists to keep. The counter and the ledger must move together.
    """
    widened = {
        (args[0], args[1])
        for args, kwargs in _alterations("upgrade")
        if kwargs.get("type_").as_generic().__class__.__name__ == "Numeric"
        and kwargs["type_"].precision is None
        and kwargs["type_"].scale is None
    }

    assert ("tenant_month_spend", "total_cost_usd") in widened
    assert ("llm_usage_events", "total_cost_usd") in widened
