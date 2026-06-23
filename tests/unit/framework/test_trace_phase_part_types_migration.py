"""Pin the non-destructive downgrade contract for trace phase part types."""

from __future__ import annotations

import importlib

import pytest

pytestmark = pytest.mark.unit


def _load_migration_module():
    return importlib.reload(importlib.import_module("migrations.versions.0106_trace_phase_part_types"))


class _FakeResult:
    def __init__(self, value: bool) -> None:
        self._value = value

    def scalar(self) -> bool:
        return self._value


class _FakeBind:
    def __init__(self, rows_exist: bool, statements: list[str]) -> None:
        self._rows_exist = rows_exist
        self._statements = statements

    def execute(self, statement: object) -> _FakeResult:
        self._statements.append(str(statement))
        return _FakeResult(self._rows_exist)


class _FakeOp:
    def __init__(self, *, rows_exist: bool) -> None:
        self.statements: list[str] = []
        self._bind = _FakeBind(rows_exist, self.statements)

    def get_bind(self) -> _FakeBind:
        return self._bind

    def drop_constraint(self, name: str, table: str, *, type_: str) -> None:
        self.statements.append(f"drop_constraint:{name}:{table}:{type_}")

    def create_check_constraint(self, name: str, table: str, condition: str) -> None:
        self.statements.append(f"create_check_constraint:{name}:{table}:{condition}")


def test_trace_phase_part_types_migration_revision_chain() -> None:
    module = _load_migration_module()

    assert module.revision == "0106_trace_phase_part_types"
    assert module.down_revision == "0105_repair_goal_foundation_schema"


def test_trace_phase_part_types_downgrade_rejects_data_loss() -> None:
    module = _load_migration_module()
    fake_op = _FakeOp(rows_exist=True)
    module.op = fake_op  # type: ignore[attr-defined]

    try:
        with pytest.raises(RuntimeError, match="trace phase conversation parts exist"):
            module.downgrade()
    finally:
        module.op = importlib.import_module("alembic").op  # type: ignore[attr-defined]

    assert all("DELETE FROM conversation_parts" not in statement for statement in fake_op.statements)
    assert not any(statement.startswith("drop_constraint") for statement in fake_op.statements)


def test_trace_phase_part_types_downgrade_keeps_old_constraint_when_safe() -> None:
    module = _load_migration_module()
    fake_op = _FakeOp(rows_exist=False)
    module.op = fake_op  # type: ignore[attr-defined]

    try:
        module.downgrade()
    finally:
        module.op = importlib.import_module("alembic").op  # type: ignore[attr-defined]

    assert all("DELETE FROM conversation_parts" not in statement for statement in fake_op.statements)
    assert any(
        statement.startswith("drop_constraint:check_part_type:conversation_parts:check")
        for statement in fake_op.statements
    )
    assert any(
        "create_check_constraint:check_part_type:conversation_parts:" in statement for statement in fake_op.statements
    )
