from __future__ import annotations

import importlib
from typing import Any

import pytest

pytestmark = pytest.mark.unit


class _AutocommitBlock:
    def __enter__(self) -> None:
        return None

    def __exit__(self, *_args: Any) -> None:
        return None


class _Context:
    def autocommit_block(self) -> _AutocommitBlock:
        return _AutocommitBlock()


def test_latency_stage_migration_creates_composite_index_without_rewriting_metrics_rows() -> None:
    module = importlib.reload(importlib.import_module("migrations.versions.0121_execution_metrics_latency_stage_query"))
    statements: list[str] = []

    class _FakeOp:
        def alter_column(self, table_name: str, column_name: str, **kwargs: Any) -> None:
            raise AssertionError(f"upgrade should not rewrite {table_name}.{column_name}: {kwargs}")

        def get_context(self) -> _Context:
            return _Context()

        def execute(self, statement: Any) -> None:
            statements.append(str(statement))

    module.op = _FakeOp()  # type: ignore[attr-defined]

    try:
        module.upgrade()
    finally:
        module.op = importlib.import_module("alembic").op  # type: ignore[attr-defined]

    assert any("CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_execution_metrics_timestamp_type" in s for s in statements)
    assert any("ON execution_metrics (timestamp, execution_type)" in s for s in statements)


def test_latency_stage_migration_downgrade_drops_index_without_rewriting_metrics_rows() -> None:
    module = importlib.reload(importlib.import_module("migrations.versions.0121_execution_metrics_latency_stage_query"))
    statements: list[str] = []

    class _FakeOp:
        def alter_column(self, table_name: str, column_name: str, **kwargs: Any) -> None:
            raise AssertionError(f"downgrade should not rewrite {table_name}.{column_name}: {kwargs}")

        def get_context(self) -> _Context:
            return _Context()

        def execute(self, statement: Any) -> None:
            statements.append(str(statement))

    module.op = _FakeOp()  # type: ignore[attr-defined]

    try:
        module.downgrade()
    finally:
        module.op = importlib.import_module("alembic").op  # type: ignore[attr-defined]

    assert any("DROP INDEX CONCURRENTLY IF EXISTS idx_execution_metrics_timestamp_type" in s for s in statements)
