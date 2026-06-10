"""Pin the legacy automation artifact retirement migration."""

from __future__ import annotations

import importlib
from typing import Any

import pytest

pytestmark = pytest.mark.unit


def _load_migration_module():
    return importlib.reload(importlib.import_module("migrations.versions.0093_retire_legacy_automation_artifacts"))


class _FakeResult:
    rowcount = 7


class _FakeBind:
    def __init__(self, statements: list[Any]) -> None:
        self._statements = statements

    def execute(self, statement: object) -> _FakeResult:
        self._statements.append(statement)
        return _FakeResult()


class _FakeOp:
    def __init__(self, statements: list[Any]) -> None:
        self._bind = _FakeBind(statements)

    def get_bind(self) -> _FakeBind:
        return self._bind


def test_legacy_automation_artifact_migration_revision_chain() -> None:
    module = _load_migration_module()

    assert module.revision == "0093_retire_legacy_automation_artifacts"
    assert module.down_revision == "0092_assign_artifacts_to_main_agent"


def test_legacy_automation_artifact_migration_hides_stale_catalog_rows() -> None:
    module = _load_migration_module()
    statements: list[Any] = []

    module.op = _FakeOp(statements)  # type: ignore[attr-defined]

    try:
        module.upgrade()
    finally:
        module.op = importlib.import_module("alembic").op  # type: ignore[attr-defined]

    assert len(statements) == 1
    sql = str(statements[0])
    assert "WITH retired_artifacts AS" in sql
    assert "UPDATE artifacts" in sql
    assert "SET is_active = false" in sql
    assert "name = ANY(:artifact_names)" in sql
    assert "created_by_user_id IS NULL" in sql
    assert "UPDATE agent_artifacts" in sql
    assert "artifact_id IN (SELECT id FROM retired_artifacts)" in sql

    binds = getattr(statements[0], "_bindparams", {})
    assert tuple(binds["artifact_names"].value) == ("draft_agent_automation", "draft_scheduled_task")
    assert isinstance(binds["artifact_names"].type, module.postgresql.ARRAY)


def test_legacy_automation_artifact_migration_downgrade_restores_stale_catalog_rows() -> None:
    module = _load_migration_module()
    statements: list[Any] = []

    module.op = _FakeOp(statements)  # type: ignore[attr-defined]

    try:
        module.downgrade()
    finally:
        module.op = importlib.import_module("alembic").op  # type: ignore[attr-defined]

    assert len(statements) == 1
    sql = str(statements[0])
    assert "WITH restored_artifacts AS" in sql
    assert "UPDATE artifacts" in sql
    assert "SET is_active = true" in sql
    assert "name = ANY(:artifact_names)" in sql
    assert "created_by_user_id IS NULL" in sql
    assert "UPDATE agent_artifacts" in sql
    assert "artifact_id IN (SELECT id FROM restored_artifacts)" in sql

    binds = getattr(statements[0], "_bindparams", {})
    assert tuple(binds["artifact_names"].value) == ("draft_agent_automation", "draft_scheduled_task")
    assert isinstance(binds["artifact_names"].type, module.postgresql.ARRAY)
