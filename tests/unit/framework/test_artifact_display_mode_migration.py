"""Pin the artifact display-mode collapse migration."""

from __future__ import annotations

import importlib

import pytest

pytestmark = pytest.mark.unit


def _load_migration_module():
    return importlib.reload(importlib.import_module("migrations.versions.0134_collapse_artifact_canvas_display_mode"))


class _FakeOp:
    def __init__(self) -> None:
        self.statements: list[object] = []
        self.created_constraints: list[tuple[str, str, str]] = []
        self.dropped_constraints: list[tuple[str, str, str | None]] = []

    def execute(self, statement: object) -> None:
        self.statements.append(statement)

    def create_check_constraint(self, name: str, table: str, condition: str) -> None:
        self.created_constraints.append((name, table, condition))

    def drop_constraint(self, name: str, table: str, *, type_: str | None = None) -> None:
        self.dropped_constraints.append((name, table, type_))


def test_artifact_display_mode_migration_revision_chain() -> None:
    module = _load_migration_module()

    assert module.revision == "0134_collapse_artifact_canvas_display_mode"
    assert module.down_revision == "0133_require_kb_source_object_keys"


def test_artifact_display_mode_upgrade_collapses_canvas_and_enforces_contract() -> None:
    module = _load_migration_module()
    fake_op = _FakeOp()
    module.op = fake_op

    try:
        module.upgrade()
    finally:
        module.op = importlib.import_module("alembic").op

    assert [str(statement) for statement in fake_op.statements] == [
        "UPDATE artifacts SET display_mode = 'panel' WHERE display_mode = 'canvas'"
    ]
    assert fake_op.created_constraints == [
        ("check_artifacts_display_mode", "artifacts", "display_mode IN ('panel', 'inline')")
    ]


def test_artifact_display_mode_downgrade_refuses_to_invent_canvas_rows() -> None:
    module = _load_migration_module()

    with pytest.raises(RuntimeError, match="cannot be safely reversed"):
        module.downgrade()
