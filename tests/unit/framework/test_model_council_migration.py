"""Pin the Model Council rename migration shape."""

from __future__ import annotations

import importlib
from typing import Any

import pytest

pytestmark = pytest.mark.unit


def _load_migration_module():
    return importlib.reload(importlib.import_module("migrations.versions.0079_retire_jedi_council_artifact"))


def test_model_council_migration_revision_chain() -> None:
    module = _load_migration_module()

    assert module.revision == "0079_retire_jedi_council_artifact"
    assert module.down_revision == "0078_backfill_invalid_gpt55_mini_models"


def test_model_council_migration_updates_runtime_rows_and_catalog() -> None:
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

    assert len(statements) == 6
    upgrade_sql = "\n".join(str(statement) for statement in statements)
    assert "UPDATE artifact_instances AS artifact" in upgrade_sql
    assert "SET artifact_type = :new_type" in upgrade_sql
    assert "jsonb_build_object('speaker', turn_value->'jedi')" in upgrade_sql
    assert "jsonb_set(content_with_speakers, '{rounds}', to_jsonb(round_count), true)" in upgrade_sql
    assert "UPDATE conversation_parts" in upgrade_sql
    assert "SET tool_name = :new_tool" in upgrade_sql
    assert "output_data->>'artifact_type' = :old_type" in upgrade_sql
    assert "output_data->>'artifact_type' = :new_type" in upgrade_sql
    assert "output_data->'content'->'turns'" in upgrade_sql
    assert "jsonb_set(part.output_data, '{content}', rounded.migrated_content, false)" in upgrade_sql
    assert "[artifact:' || :old_type" in upgrade_sql
    assert "UPDATE artifacts" in upgrade_sql
    assert "SET is_active = false" in upgrade_sql

    bind_values = {
        name: bind.value for statement in statements for name, bind in getattr(statement, "_bindparams", {}).items()
    }
    assert bind_values["old_type"] == "jedi_council_debate"
    assert bind_values["new_type"] == "model_council_debate"
    assert bind_values["old_tool"] == "jedi_council"
    assert bind_values["new_tool"] == "model_council"


def test_model_council_migration_downgrade_reverses_runtime_rows() -> None:
    module = _load_migration_module()
    statements: list[Any] = []

    class _FakeOp:
        def execute(self, statement: object) -> None:
            statements.append(statement)

    module.op = _FakeOp()  # type: ignore[attr-defined]

    try:
        module.downgrade()
    finally:
        module.op = importlib.import_module("alembic").op  # type: ignore[attr-defined]

    assert len(statements) == 6
    downgrade_sql = "\n".join(str(statement) for statement in statements)
    assert "UPDATE artifact_instances AS artifact" in downgrade_sql
    assert "SET artifact_type = :old_type" in downgrade_sql
    assert "content - 'rounds'" in downgrade_sql
    assert "jsonb_build_object('jedi', turn_value->'speaker')" in downgrade_sql
    assert "SET tool_name = :old_tool" in downgrade_sql
    assert "output_data->>'artifact_type' = :new_type" in downgrade_sql
    assert "output_data->>'artifact_type' = :old_type" in downgrade_sql
    assert "jsonb_set(part.output_data, '{content}', migrated.migrated_content, false)" in downgrade_sql
    assert "SET is_active = true" in downgrade_sql
