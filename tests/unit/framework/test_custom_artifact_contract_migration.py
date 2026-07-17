"""Pin the deployed custom-artifact contract migration."""

from __future__ import annotations

import importlib
from typing import Any

import pytest

pytestmark = pytest.mark.unit


def _migration():
    return importlib.reload(importlib.import_module("migrations.versions.0142_migrate_custom_artifact_contract"))


class _FakeOp:
    def __init__(self, statements: list[str]) -> None:
        self.statements = statements

    def execute(self, statement: str) -> None:
        self.statements.append(statement)


def test_custom_artifact_contract_migration_converts_only_lossless_legacy_specs() -> None:
    migration = _migration()
    statements: list[str] = []
    original_op: Any = migration.op
    migration.op = _FakeOp(statements)  # type: ignore[assignment]
    try:
        migration.upgrade()
    finally:
        migration.op = original_op

    assert migration.revision == "0142_migrate_custom_artifact_contract"
    assert migration.down_revision == "0141_merge_custom_artifact_guardrails_heads"
    assert len(statements) == 4
    sql = "\n".join(statements)
    assert "bool_and(field.value->>'kind' IN ('text', 'list'))" in sql
    assert "SET available = false" in sql
    assert "render_spec = NULL" in sql
    assert "state @> '{\"discarded\": true}'::jsonb" in sql
    assert "state = artifact.state - 'discarded' - 'discarded_at'" in sql
    assert "SET content = '{}'::jsonb" in sql
    assert "UPDATE conversation_markers AS marker" in sql


def test_custom_artifact_contract_migration_refuses_unsafe_downgrade() -> None:
    with pytest.raises(RuntimeError, match="cannot be reversed safely"):
        _migration().downgrade()
