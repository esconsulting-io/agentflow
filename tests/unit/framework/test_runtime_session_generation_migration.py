"""Schema contract for opaque runtime-session generation fencing."""

from __future__ import annotations

import importlib
from typing import Any

import pytest

pytestmark = [pytest.mark.unit, pytest.mark.fast]


class _FakeOp:
    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []

    def __getattr__(self, name: str):
        def record(*args: Any, **kwargs: Any) -> None:
            self.calls.append((name, args, kwargs))

        return record


def test_runtime_session_generation_migration_creates_standalone_opaque_tables() -> None:
    module = importlib.reload(importlib.import_module("migrations.versions.0197_opaque_runtime_session_generations"))
    fake_op = _FakeOp()
    original_op = module.op
    module.op = fake_op  # type: ignore[attr-defined]
    try:
        module.upgrade()
    finally:
        module.op = original_op  # type: ignore[attr-defined]

    assert module.down_revision == "0196_budget_ledger_indexes"
    create_tables = [args[0] for name, args, _kwargs in fake_op.calls if name == "create_table"]
    assert create_tables == [
        "runtime_session_generations",
        "runtime_session_snapshots",
        "runtime_session_scope_members",
    ]
    assert not any(name == "add_column" for name, _args, _kwargs in fake_op.calls)
    assert not any(
        table_name in {"runtime_context_snapshots", "runtime_budget_snapshots"} for table_name in create_tables
    )


def test_runtime_session_models_match_generation_and_snapshot_contract() -> None:
    from framework.database.migration_models import RuntimeSessionGeneration, RuntimeSessionSnapshot

    family = RuntimeSessionGeneration.__table__
    assert set(family.primary_key.columns) == {family.c.principal_key, family.c.session_family}
    assert {"generation", "expires_at", "created_at", "updated_at"} <= set(family.c.keys())

    snapshot = RuntimeSessionSnapshot.__table__
    assert {
        "principal_key",
        "session_family",
        "generation",
        "context_digest",
        "context_document",
        "expires_at",
        "revoked_at",
    } <= set(snapshot.c.keys())
    assert snapshot.c.principal_key.nullable is False
    assert snapshot.c.session_family.nullable is False
    assert snapshot.c.generation.nullable is False
    assert any(index.name == "runtime_session_snapshots_generation_idx" for index in snapshot.indexes)
