"""Pin removal of duplicate persisted agent tool read state."""

from __future__ import annotations

import importlib
from pathlib import Path
from typing import Any

from framework.database.migration_models import Agent


def _load_migration_module():
    return importlib.reload(importlib.import_module("migrations.versions.0124_agent_tool_read_authority"))


def test_agent_tool_read_authority_revision_chain() -> None:
    module = _load_migration_module()

    assert module.revision == "0124_agent_tool_read_authority"
    assert module.down_revision == "0123_agent_tool_assignment_authority"


def test_agent_tool_read_authority_upgrade_and_safe_downgrade_contract() -> None:
    module = _load_migration_module()
    actions: list[tuple[str, Any]] = []

    class _FakeOp:
        def execute(self, statement: str) -> None:
            actions.append(("execute", statement))

        def drop_column(self, table: str, column: str) -> None:
            actions.append(("drop_column", (table, column)))

        def add_column(self, table: str, column: Any) -> None:
            actions.append(("add_column", (table, column)))

    module.op = _FakeOp()  # type: ignore[assignment]
    try:
        module.upgrade()
        module.downgrade()
    finally:
        module.op = importlib.import_module("alembic").op  # type: ignore[assignment]

    assert [action for action, _ in actions] == [
        "execute",
        "execute",
        "execute",
        "execute",
        "drop_column",
        "add_column",
        "execute",
        "execute",
        "execute",
    ]
    assert actions[0][1] == "DELETE FROM tools WHERE is_system_tool = true AND name = 'reflection'"
    assert actions[4][1] == ("agents", "tool_count")
    table, column = actions[5][1]
    assert table == "agents"
    assert column.name == "tool_count"
    assert column.nullable is False
    assert str(column.server_default.arg) == "0"
    assert "tools.is_active = true" in actions[6][1]
    assert "'tool_assignments'" in actions[1][1]
    assert "target.value - 'tool_count'" in actions[2][1]
    assert "->'target') - 'tool_count'::text" in actions[3][1]


def test_runtime_model_drops_tool_count_but_historical_baseline_retains_it() -> None:
    assert "tool_count" not in Agent.__table__.c

    baseline = Path("migrations/versions/0001_baseline_schema.py").read_text(encoding="utf-8")
    assert 'sa.Column("tool_count", sa.Integer(), nullable=False, server_default="0")' in baseline
