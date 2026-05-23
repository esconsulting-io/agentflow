"""Pin the non-destructive shape of the prompt-config split migration."""

from __future__ import annotations

import importlib

import pytest

pytestmark = pytest.mark.unit


def test_prompt_config_split_migration_preserves_rows():
    module = importlib.reload(importlib.import_module("migrations.versions.0071_prompt_config_static_dynamic_split"))

    added_columns: list[tuple[str, str]] = []
    dropped_columns: list[tuple[str, str]] = []
    raw_sql: list[str] = []

    class _FakeOp:
        def add_column(self, table: str, column: object) -> None:
            added_columns.append((table, column.name))  # type: ignore[attr-defined]

        def drop_column(self, table: str, name: str) -> None:
            dropped_columns.append((table, name))

        def execute(self, statement: object) -> None:
            raw_sql.append(str(statement))

    module.op = _FakeOp()  # type: ignore[attr-defined]

    try:
        module.upgrade()
        module.downgrade()
    finally:
        module.op = importlib.import_module("alembic").op  # type: ignore[attr-defined]

    sql = "\n".join(raw_sql)
    assert "DELETE FROM prompt_configs" not in sql
    assert "UPDATE prompt_configs" in sql
    assert "static_block_ids = split_legacy.static_ids" in sql
    assert "dynamic_block_ids = split_legacy.dynamic_ids" in sql
    assert "SET block_ids = merged_new.block_ids" in sql
    for block_id in (
        "available_artifacts",
        "available_knowledge_bases",
        "available_skills",
        "company_context",
    ):
        assert block_id in sql

    assert added_columns == [
        ("prompt_configs", "static_block_ids"),
        ("prompt_configs", "dynamic_block_ids"),
        ("prompt_configs", "block_ids"),
    ]
    assert dropped_columns == [
        ("prompt_configs", "block_ids"),
        ("prompt_configs", "dynamic_block_ids"),
        ("prompt_configs", "static_block_ids"),
    ]
