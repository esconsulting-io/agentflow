"""Pin the agent-tool assignment authority schema migration."""

from __future__ import annotations

import importlib
from typing import Any

from sqlalchemy import CheckConstraint

from framework.database.migration_models import AgentTools


def _load_migration_module():
    return importlib.reload(importlib.import_module("migrations.versions.0123_agent_tool_assignment_authority"))


def test_agent_tool_assignment_authority_revision_chain() -> None:
    module = _load_migration_module()

    assert module.revision == "0123_agent_tool_assignment_authority"
    assert module.down_revision == "0122_merge_goal_execution_heads"


def test_agent_tool_assignment_authority_upgrade_and_downgrade_contract() -> None:
    module = _load_migration_module()
    actions: list[tuple[str, Any]] = []

    class _FakeOp:
        def add_column(self, table: str, column: Any) -> None:
            actions.append(("add_column", (table, column)))

        def create_check_constraint(self, name: str, table: str, condition: str) -> None:
            actions.append(("create_check_constraint", (name, table, condition)))

        def alter_column(self, table: str, column: str, **kwargs: Any) -> None:
            actions.append(("alter_column", (table, column, kwargs)))

        def get_bind(self) -> _FakeOp:
            return self

        def exec_driver_sql(self, statement: str) -> Any:
            actions.append(("execute", statement))
            return type("Result", (), {"rowcount": 2})()

        def create_foreign_key(
            self,
            name: str,
            source: str,
            target: str,
            local_cols: list[str],
            remote_cols: list[str],
            **kwargs: Any,
        ) -> None:
            actions.append(("create_foreign_key", (name, source, target, local_cols, remote_cols, kwargs)))

        def drop_constraint(self, name: str, table: str, **kwargs: Any) -> None:
            actions.append(("drop_constraint", (name, table, kwargs)))

        def drop_column(self, table: str, column: str) -> None:
            actions.append(("drop_column", (table, column)))

    module.op = _FakeOp()  # type: ignore[assignment]
    try:
        module.upgrade()
        module.downgrade()
    finally:
        module.op = importlib.import_module("alembic").op  # type: ignore[assignment]

    assert [action for action, _ in actions] == [
        "add_column",
        "create_check_constraint",
        "execute",
        "execute",
        "alter_column",
        "create_check_constraint",
        "execute",
        "create_foreign_key",
        "drop_constraint",
        "drop_constraint",
        "drop_constraint",
        "drop_column",
    ]

    table, column = actions[0][1]
    assert table == "agent_tools"
    assert column.name == "assignment_source"
    assert column.nullable is False
    assert str(column.server_default.arg) == "user"
    assert actions[2][1] == "UPDATE agent_tools SET config = '{}'::jsonb WHERE config IS NULL"
    assert actions[3][1] == (
        "UPDATE agent_tools SET config = config - 'disabled_reason' WHERE config ? 'disabled_reason'"
    )
    assert actions[4][1] == ("agent_tools", "config", {"nullable": False})
    assert actions[5][1] == (
        "check_agent_tools_config_object",
        "agent_tools",
        "jsonb_typeof(config) = 'object'",
    )
    assert actions[6][1] == "DELETE FROM agent_tools WHERE tool_name NOT IN (SELECT name FROM tools)"

    fk_name, source, target, local_cols, remote_cols, fk_kwargs = actions[7][1]
    assert fk_name == "fk_agent_tools_tool_name_tools_name"
    assert (source, target, local_cols, remote_cols) == (
        "agent_tools",
        "tools",
        ["tool_name"],
        ["name"],
    )
    assert fk_kwargs == {"ondelete": "CASCADE", "onupdate": "CASCADE"}


def test_agent_tool_assignment_model_matches_authority_contract() -> None:
    source_column = AgentTools.__table__.c.assignment_source
    tool_name_column = AgentTools.__table__.c.tool_name
    config_column = AgentTools.__table__.c.config
    constraints = {
        constraint.name: str(constraint.sqltext)
        for constraint in AgentTools.__table__.constraints
        if isinstance(constraint, CheckConstraint)
    }

    assert source_column.nullable is False
    assert str(source_column.server_default.arg) == "user"
    assert config_column.nullable is False
    assert constraints["check_agent_tools_assignment_source"] == ("assignment_source IN ('system_default', 'user')")
    assert constraints["check_agent_tools_config_object"] == "jsonb_typeof(config) = 'object'"
    assert {foreign_key.target_fullname for foreign_key in tool_name_column.foreign_keys} == {"tools.name"}
