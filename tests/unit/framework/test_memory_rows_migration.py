"""Pin the memory row migration contract."""

from __future__ import annotations

import importlib
from typing import Any

import pytest

pytestmark = pytest.mark.unit


def _load_migration_module():
    return importlib.reload(importlib.import_module("migrations.versions.0088_memory_rows"))


def test_memory_rows_migration_revision_chain() -> None:
    module = _load_migration_module()

    assert module.revision == "0088_memory_rows"
    assert module.down_revision == "0087_merge_0086_heads"


def test_memory_rows_migration_preserves_each_legacy_block_as_one_row() -> None:
    module = _load_migration_module()
    actions: list[tuple[str, Any]] = []

    class _FakeOp:
        def create_table(self, table: str, *columns: object, **kwargs: Any) -> None:
            actions.append(("create_table", table))

        def execute(self, statement: object) -> None:
            actions.append(("execute", str(statement)))

        def create_index(self, name: str, table: str, columns: list[str]) -> None:
            actions.append(("create_index", (name, table, columns)))

        def drop_table(self, table: str) -> None:
            actions.append(("drop_table", table))

    module.op = _FakeOp()  # type: ignore[assignment]

    try:
        module.upgrade()
    finally:
        module.op = importlib.import_module("alembic").op  # type: ignore[assignment]

    migration_sql = "\n".join(statement for action, statement in actions if action == "execute")
    assert "btrim(mb.content) AS content" in migration_sql
    assert "regexp_split_to_table(mb.content" not in migration_sql
    assert "regexp_replace(" not in migration_sql
    assert "WHERE btrim(cleaned.content) <> ''" in migration_sql
    assert "FROM memory_blocks mb" in migration_sql
    assert ("drop_table", "memory_blocks") in actions
