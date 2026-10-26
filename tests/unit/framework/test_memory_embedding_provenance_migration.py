"""Contracts for archival-memory embedding provenance migration."""

from __future__ import annotations

import importlib
from typing import Any

import pytest

pytestmark = [pytest.mark.unit, pytest.mark.fast]


class _Op:
    def __init__(self) -> None:
        self.added_columns: list[tuple[str, Any]] = []
        self.statements: list[Any] = []
        self.created_indexes: list[tuple[str, str, list[str], dict[str, Any]]] = []
        self.dropped_indexes: list[tuple[str, str]] = []
        self.dropped_columns: list[tuple[str, str]] = []
        self.calls: list[tuple[str, str]] = []

    def add_column(self, table_name: str, column: Any) -> None:
        self.added_columns.append((table_name, column))
        self.calls.append(("add_column", column.name))

    def create_index(self, name: str, table_name: str, columns: list[str], **kwargs: Any) -> None:
        self.created_indexes.append((name, table_name, columns, kwargs))
        self.calls.append(("create_index", name))

    def execute(self, statement: Any) -> None:
        self.statements.append(statement)

    def drop_column(self, table_name: str, column_name: str) -> None:
        self.dropped_columns.append((table_name, column_name))
        self.calls.append(("drop_column", column_name))

    def drop_index(self, name: str, *, table_name: str) -> None:
        self.dropped_indexes.append((name, table_name))
        self.calls.append(("drop_index", name))


def _migration() -> Any:
    return importlib.reload(importlib.import_module("migrations.versions.0242_memory_embedding_provenance"))


def test_upgrade_adds_nullable_provenance_without_guessing_historical_models() -> None:
    migration = _migration()
    fake_op = _Op()
    original_op = migration.op
    migration.op = fake_op
    try:
        migration.upgrade()
    finally:
        migration.op = original_op

    [(table_name, column)] = fake_op.added_columns
    assert table_name == "memories"
    assert column.name == "content_embedding_model"
    assert column.nullable is True
    assert column.server_default is None

    assert fake_op.statements == []
    assert fake_op.created_indexes == []

    from framework.database.migration_models import Memory

    assert "idx_memories_archival_embedding_model" not in {index.name for index in Memory.__table__.indexes}
    assert "idx_memories_archival_missing_embedding" not in {index.name for index in Memory.__table__.indexes}


def test_downgrade_removes_embedding_provenance_schema() -> None:
    migration = _migration()
    fake_op = _Op()
    original_op = migration.op
    migration.op = fake_op
    try:
        migration.downgrade()
    finally:
        migration.op = original_op

    assert fake_op.dropped_columns == [("memories", "content_embedding_model")]
    assert fake_op.dropped_indexes == []
    assert fake_op.calls[-1] == ("drop_column", "content_embedding_model")
