"""Scheduled-task artifact state key normalization migration."""

from __future__ import annotations

import importlib
from typing import Any

import pytest

pytestmark = pytest.mark.unit


def _load_migration_module():
    return importlib.reload(importlib.import_module("migrations.versions.0079_normalize_scheduled_task_artifact_state"))


def test_scheduled_task_state_migration_revision_chain() -> None:
    module = _load_migration_module()

    assert module.revision == "0079_normalize_scheduled_task_artifact_state"
    assert module.down_revision == "0078_backfill_invalid_gpt55_mini_models"


def test_scheduled_task_state_migration_rewrites_prefixed_keys() -> None:
    module = _load_migration_module()
    statements: list[Any] = []

    class _FakeOp:
        def execute(self, statement: object) -> None:
            statements.append(statement)

    module.op = _FakeOp()  # type: ignore[attr-defined]

    try:
        module.upgrade()
    finally:
        module.op = importlib.import_module("alembic").op  # type: ignore[attr-defined]

    assert len(statements) == 1
    migration_sql = str(statements[0])
    assert "UPDATE artifact_instances" in migration_sql
    assert "artifact_type = 'draft_scheduled_task'" in migration_sql
    assert "'scheduled_task_uuid'" in migration_sql
    assert "jsonb_build_object('task_uuid'" in migration_sql
    assert "jsonb_build_object('backend_updated_at'" in migration_sql
    assert "jsonb_build_object('save_failed_at'" in migration_sql


def test_scheduled_task_state_migration_downgrade_is_noop() -> None:
    module = _load_migration_module()
    statements: list[object] = []

    class _FakeOp:
        def execute(self, statement: object) -> None:
            statements.append(statement)

    module.op = _FakeOp()  # type: ignore[attr-defined]

    try:
        module.downgrade()
    finally:
        module.op = importlib.import_module("alembic").op  # type: ignore[attr-defined]

    assert statements == []
