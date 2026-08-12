"""Pin artifact availability and assignment authority schema contracts."""

from __future__ import annotations

import importlib
from typing import Any

from sqlalchemy import CheckConstraint

from framework.database.migration_models import AgentArtifacts, ArtifactModel


def _load_migration_module():
    return importlib.reload(
        importlib.import_module("migrations.versions.0138_artifact_availability_assignment_authority")
    )


def test_artifact_assignment_authority_revision_chain() -> None:
    module = _load_migration_module()

    assert module.revision == "0138_artifact_availability_assignment_authority"
    assert module.down_revision == "0137_kb_creation_operations"


def test_artifact_assignment_authority_upgrade_and_downgrade_contract() -> None:
    module = _load_migration_module()
    actions: list[tuple[str, Any]] = []

    class _FakeOp:
        def drop_index(self, name: str, **kwargs: Any) -> None:
            actions.append(("drop_index", (name, kwargs)))

        def alter_column(self, table: str, column: str, **kwargs: Any) -> None:
            actions.append(("alter_column", (table, column, kwargs)))

        def create_index(self, name: str, table: str, columns: list[str]) -> None:
            actions.append(("create_index", (name, table, columns)))

        def add_column(self, table: str, column: Any) -> None:
            actions.append(("add_column", (table, column)))

        def create_check_constraint(self, name: str, table: str, condition: str) -> None:
            actions.append(("create_check_constraint", (name, table, condition)))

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
        "drop_index",
        "alter_column",
        "create_index",
        "add_column",
        "create_check_constraint",
        "drop_constraint",
        "drop_column",
        "drop_index",
        "alter_column",
        "create_index",
    ]
    table, column = actions[3][1]
    assert table == "agent_artifacts"
    assert column.name == "assignment_source"
    assert column.nullable is False
    assert str(column.server_default.arg) == "user"


def test_artifact_models_match_authority_contract() -> None:
    constraints = {
        constraint.name: str(constraint.sqltext)
        for constraint in AgentArtifacts.__table__.constraints
        if isinstance(constraint, CheckConstraint)
    }

    assert "available" in ArtifactModel.__table__.c
    assert "enabled" not in ArtifactModel.__table__.c
    assert AgentArtifacts.__table__.c.assignment_source.nullable is False
    assert str(AgentArtifacts.__table__.c.assignment_source.server_default.arg) == "user"
    assert constraints["check_agent_artifacts_assignment_source"] == ("assignment_source IN ('system_default', 'user')")


def test_artifact_definition_json_none_is_stored_as_sql_null() -> None:
    for column_name in ("render_spec", "example_content", "example_data"):
        column = ArtifactModel.__table__.c[column_name]

        assert column.nullable is True
        assert column.type.none_as_null is True
