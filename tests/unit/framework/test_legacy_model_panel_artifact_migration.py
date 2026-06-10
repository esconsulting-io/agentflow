"""Pin the legacy model-panel artifact retirement migration."""

from __future__ import annotations

import importlib
from typing import Any

import pytest

pytestmark = pytest.mark.unit


def _load_migration_module():
    return importlib.reload(importlib.import_module("migrations.versions.0091_retire_legacy_model_panel_artifacts"))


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


def test_legacy_model_panel_migration_revision_chain() -> None:
    module = _load_migration_module()

    assert module.revision == "0091_retire_legacy_model_panel_artifacts"
    assert module.down_revision == "0090_merge_0089_heads"


def test_legacy_model_panel_migration_updates_runtime_rows_and_hides_catalog() -> None:
    module = _load_migration_module()
    statements: list[Any] = []

    module.op = _FakeOp(statements)  # type: ignore[attr-defined]

    try:
        module.upgrade()
    finally:
        module.op = importlib.import_module("alembic").op  # type: ignore[attr-defined]

    assert len(statements) == 9
    upgrade_sql = "\n".join(str(statement) for statement in statements)
    bind_names = {name for statement in statements for name in getattr(statement, "_bindparams", {})}
    assert "art_" not in bind_names
    assert "UPDATE artifact_instances" in upgrade_sql
    assert "SET artifact_type = :new_type" in upgrade_sql
    assert "WHERE artifact_type = :old_type" in upgrade_sql
    assert "UPDATE conversation_parts" in upgrade_sql
    assert "SET tool_name = :new_tool" in upgrade_sql
    assert "WHERE tool_name = :old_tool" in upgrade_sql
    assert "replace(output_data->>'type', :old_event_prefix, :new_event_prefix)" in upgrade_sql
    assert "output_data->>'artifact_type' = :old_type" in upgrade_sql
    assert "WITH source_parts AS" in upgrade_sql
    assert "FROM artifact_instances AS artifact" in upgrade_sql
    assert "SELECT DISTINCT artifact.created_by_part_id AS part_id" in upgrade_sql
    assert "artifact.created_by_part_id IS NOT NULL" in upgrade_sql
    assert "part.id = source.part_id" in upgrade_sql
    assert "part.part_type = 'agent_text'" in upgrade_sql
    assert "regexp_replace(" in upgrade_sql
    assert "'\\[artifact:' || :old_type || ':' || '(art_[[:alnum:]_]+)\\]'" in upgrade_sql
    assert "'[artifact:' || :new_type || ':\\1]'" in upgrade_sql
    assert "'g'" in upgrade_sql
    assert "WITH RECURSIVE" not in upgrade_sql
    assert "part.content ~" not in upgrade_sql
    assert "[artifact:' || :old_type" in upgrade_sql
    assert "LIKE ('%[artifact:'" not in upgrade_sql
    assert "UPDATE artifacts" in upgrade_sql
    assert "SET is_active = :is_active" in upgrade_sql
    assert "created_by_user_id IS NULL" in upgrade_sql

    bound_pairs = [
        (
            getattr(statement, "_bindparams", {}).get("old_type").value,
            getattr(statement, "_bindparams", {}).get("new_type").value,
        )
        for statement in statements
        if "old_type" in getattr(statement, "_bindparams", {}) and "new_type" in getattr(statement, "_bindparams", {})
    ]
    assert ("model_council_debate", "model_council") in bound_pairs
    assert ("model_ballot", "model_election") in bound_pairs

    tool_bindings = [
        (
            getattr(statement, "_bindparams", {}).get("old_tool").value,
            getattr(statement, "_bindparams", {}).get("new_tool").value,
        )
        for statement in statements
        if "old_tool" in getattr(statement, "_bindparams", {}) and "new_tool" in getattr(statement, "_bindparams", {})
    ]
    assert tool_bindings == [("model_ballot", "model_election")]

    catalog_updates = [
        getattr(statement, "_bindparams", {})
        for statement in statements
        if "catalog_name" in getattr(statement, "_bindparams", {})
    ]
    assert [(binds["catalog_name"].value, binds["is_active"].value) for binds in catalog_updates] == [
        ("model_council_debate", False),
        ("model_ballot", False),
    ]


def test_legacy_model_panel_migration_downgrade_restores_catalog_and_runtime_rows() -> None:
    module = _load_migration_module()
    statements: list[Any] = []

    module.op = _FakeOp(statements)  # type: ignore[attr-defined]

    try:
        module.downgrade()
    finally:
        module.op = importlib.import_module("alembic").op  # type: ignore[attr-defined]

    assert len(statements) == 9
    downgrade_sql = "\n".join(str(statement) for statement in statements)
    bind_names = {name for statement in statements for name in getattr(statement, "_bindparams", {})}
    assert "art_" not in bind_names
    assert "SET is_active = :is_active" in downgrade_sql
    assert "created_by_user_id IS NULL" in downgrade_sql
    assert "SET artifact_type = :new_type" in downgrade_sql
    assert "output_data->>'artifact_type' = :old_type" in downgrade_sql
    assert "WITH source_parts AS" in downgrade_sql
    assert "SELECT DISTINCT artifact.created_by_part_id AS part_id" in downgrade_sql
    assert "artifact.created_by_part_id IS NOT NULL" in downgrade_sql
    assert "part.id = source.part_id" in downgrade_sql
    assert "part.part_type = 'agent_text'" in downgrade_sql
    assert "regexp_replace(" in downgrade_sql
    assert "'\\[artifact:' || :old_type || ':' || '(art_[[:alnum:]_]+)\\]'" in downgrade_sql
    assert "'[artifact:' || :new_type || ':\\1]'" in downgrade_sql
    assert "'g'" in downgrade_sql
    assert "WITH RECURSIVE" not in downgrade_sql
    assert "part.content ~" not in downgrade_sql
    assert "[artifact:' || :old_type" in downgrade_sql
    assert "LIKE ('%[artifact:'" not in downgrade_sql

    bound_pairs = [
        (
            getattr(statement, "_bindparams", {}).get("old_type").value,
            getattr(statement, "_bindparams", {}).get("new_type").value,
        )
        for statement in statements
        if "old_type" in getattr(statement, "_bindparams", {}) and "new_type" in getattr(statement, "_bindparams", {})
    ]
    assert ("model_council", "model_council_debate") in bound_pairs
    assert ("model_election", "model_ballot") in bound_pairs

    tool_bindings = [
        (
            getattr(statement, "_bindparams", {}).get("old_tool").value,
            getattr(statement, "_bindparams", {}).get("new_tool").value,
        )
        for statement in statements
        if "old_tool" in getattr(statement, "_bindparams", {}) and "new_tool" in getattr(statement, "_bindparams", {})
    ]
    assert tool_bindings == [("model_election", "model_ballot")]

    catalog_updates = [
        getattr(statement, "_bindparams", {})
        for statement in statements
        if "catalog_name" in getattr(statement, "_bindparams", {})
    ]
    assert [(binds["catalog_name"].value, binds["is_active"].value) for binds in catalog_updates] == [
        ("model_ballot", True),
        ("model_council_debate", True),
    ]
