from __future__ import annotations

import importlib
from typing import Any

import pytest

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def test_separate_embedding_availability_migration_is_on_current_head() -> None:
    migration = importlib.import_module("migrations.versions.0202_separate_embedding_model_availability")

    assert migration.revision == "0202_separate_embedding_model_availability"
    assert migration.down_revision == "0201_merge_agent_top_p_and_lab_session_heads"


def test_separate_embedding_availability_migration_updates_both_persistence_surfaces() -> None:
    migration = importlib.reload(
        importlib.import_module("migrations.versions.0202_separate_embedding_model_availability")
    )
    actions: list[tuple[str, Any]] = []

    class _FakeOp:
        def add_column(self, table: str, column: Any) -> None:
            actions.append(("add_column", (table, column)))

        def execute(self, statement: Any) -> None:
            actions.append(("execute", str(statement)))

        def drop_column(self, table: str, column: str) -> None:
            actions.append(("drop_column", (table, column)))

    original_op = migration.op
    migration.op = _FakeOp()  # type: ignore[assignment]
    try:
        migration.upgrade()
        with pytest.raises(RuntimeError, match="cannot be downgraded"):
            migration.downgrade()
    finally:
        migration.op = original_op

    added = [payload for action, payload in actions if action == "add_column"]
    assert len(added) == 1
    assert added[0][0] == "tenant_config"
    assert added[0][1].name == "llm_enabled_embedding_models"
    assert added[0][1].nullable is False
    assert "text-embedding-3-small" in str(added[0][1].server_default.arg)
    assert "text-embedding-3-large" not in str(added[0][1].server_default.arg)

    sql = " ".join(payload for action, payload in actions if action == "execute")
    assert "UPDATE llm_configurations" in sql
    assert "jsonb_array_elements_text" in sql
    assert "NOT LIKE '%embedding%'" in sql
    assert "UPDATE tenant_config" in sql
    assert "HAVING COUNT(*) = 1" in sql
    assert "openai/text-embedding-3-large" in sql
    assert "is_active IS TRUE" in sql
    assert "deleted_at IS NULL" in sql
    assert not [payload for action, payload in actions if action == "drop_column"]
