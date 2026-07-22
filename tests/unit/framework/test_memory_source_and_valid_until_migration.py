"""Pin the memory provenance and expiry migration contract."""

from __future__ import annotations

import importlib
from typing import Any

import pytest

pytestmark = pytest.mark.unit


def _load_migration_module():
    return importlib.reload(importlib.import_module("migrations.versions.0153_memory_source_and_valid_until"))


class _FakeOp:
    def __init__(self) -> None:
        self.calls: list[tuple[str, Any]] = []

    def add_column(self, table: str, column: object) -> None:
        self.calls.append(("add_column", (table, column)))

    def drop_column(self, table: str, column: str) -> None:
        self.calls.append(("drop_column", (table, column)))


def _run(direction: str) -> list[tuple[str, Any]]:
    module = _load_migration_module()
    fake_op = _FakeOp()
    module.op = fake_op  # type: ignore[attr-defined]
    try:
        getattr(module, direction)()
    finally:
        module.op = importlib.import_module("alembic").op  # type: ignore[attr-defined]
    return fake_op.calls


def test_memory_provenance_migration_revision_chain() -> None:
    module = _load_migration_module()

    assert module.revision == "0153_memory_source_and_valid_until"
    assert module.down_revision == "0152_tenant_enabled_llm_models"


def test_upgrade_adds_nullable_columns_transactionally() -> None:
    calls = _run("upgrade")

    assert [call[0] for call in calls] == ["add_column", "add_column"]
    columns = [call[1][1] for call in calls[:2]]
    assert [(column.name, column.nullable) for column in columns] == [
        ("source_conversation_id", True),
        ("valid_until", True),
    ]


def test_downgrade_removes_columns_in_reverse_order() -> None:
    calls = _run("downgrade")

    assert calls == [
        ("drop_column", ("memories", "valid_until")),
        ("drop_column", ("memories", "source_conversation_id")),
    ]
