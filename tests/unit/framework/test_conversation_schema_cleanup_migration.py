"""Pin the cleanup shape of the conversation schema contract migration."""

from __future__ import annotations

import importlib
from typing import Any

import pytest

pytestmark = pytest.mark.unit


def _collect_upgrade_sql() -> list[str]:
    module = importlib.reload(importlib.import_module("migrations.versions.0077_conversation_schema_cleanup"))
    raw_sql: list[str] = []

    class _FakeOp:
        def execute(self, statement: object) -> None:
            raw_sql.append(str(statement))

        def create_check_constraint(self, name: str, _table: str, condition: str) -> None:
            raw_sql.append(f"CREATE CHECK {name}: {condition}")

        def __getattr__(self, _name: str) -> Any:
            def _noop(*_args: Any, **_kwargs: Any) -> None:
                return None

            return _noop

    module.op = _FakeOp()  # type: ignore[attr-defined]

    try:
        module.upgrade()
    finally:
        module.op = importlib.import_module("alembic").op  # type: ignore[attr-defined]

    return raw_sql


def _collect_downgrade_alter_columns() -> list[tuple[str, str, dict[str, Any]]]:
    module = importlib.reload(importlib.import_module("migrations.versions.0077_conversation_schema_cleanup"))
    alter_columns: list[tuple[str, str, dict[str, Any]]] = []

    class _FakeOp:
        def alter_column(self, table: str, column: str, **kwargs: Any) -> None:
            alter_columns.append((table, column, kwargs))

        def __getattr__(self, _name: str) -> Any:
            def _noop(*_args: Any, **_kwargs: Any) -> None:
                return None

            return _noop

    module.op = _FakeOp()  # type: ignore[attr-defined]

    try:
        module.downgrade()
    finally:
        module.op = importlib.import_module("alembic").op  # type: ignore[attr-defined]

    return alter_columns


def test_conversation_schema_cleanup_deletes_retired_markers_before_narrowing_kind() -> None:
    raw_sql = _collect_upgrade_sql()
    upgrade_sql = "\n".join(raw_sql)
    retired_delete_sql = next(statement for statement in raw_sql if "DELETE FROM conversation_markers" in statement)

    assert upgrade_sql.index("DELETE FROM conversation_markers") < upgrade_sql.index(
        "Cannot narrow conversation_markers.kind"
    )
    for retired_kind in (
        "read_cursor",
        "pinned",
        "archived",
        "muted",
        "snoozed",
        "dismissed",
        "notification_level",
        "blocked",
        "scheduled",
        "failed",
        "cancelled",
        "in_progress",
        "complete",
    ):
        assert f"'{retired_kind}'" in retired_delete_sql
    for active_kind in ("needs_approval", "needs_reply", "needs_review"):
        assert f"'{active_kind}'" not in retired_delete_sql


def test_conversation_schema_cleanup_repairs_duplicate_seq_before_unique_index() -> None:
    raw_sql = _collect_upgrade_sql()
    upgrade_sql = "\n".join(raw_sql)
    repair_sql = next(statement for statement in raw_sql if "WITH affected_conversations AS" in statement)

    assert upgrade_sql.index("WITH affected_conversations AS") < upgrade_sql.index("SET next_conversation_part_seq")
    assert upgrade_sql.index("WITH affected_conversations AS") < upgrade_sql.index(
        "Cannot make conversation_parts(conversation_id, seq) unique"
    )
    assert "row_number() OVER" in repair_sql
    assert "tool_request" in repair_sql
    assert "tool_response" in repair_sql
    assert "sub_agent_request" in repair_sql
    assert "sub_agent_response" in repair_sql


def test_conversation_schema_cleanup_enforces_json_object_bags() -> None:
    raw_sql = _collect_upgrade_sql()
    upgrade_sql = "\n".join(raw_sql)

    for table, column, constraint_name in (
        ("conversations", "extra_metadata", "check_conversations_extra_metadata_object"),
        ("conversation_parts", "display_metadata", "check_conversation_parts_display_metadata_object"),
        ("conversation_parts", "extra_metadata", "check_conversation_parts_extra_metadata_object"),
        ("conversation_context_refs", "extra_metadata", "check_conversation_context_refs_extra_metadata_object"),
        ("conversation_runs", "extra_metadata", "check_conversation_runs_extra_metadata_object"),
        ("conversation_markers", "value", "check_conversation_markers_value_object"),
    ):
        assert f"Cannot make {table}.{column} a non-null JSON object bag" in upgrade_sql
        assert f"CREATE CHECK {constraint_name}: jsonb_typeof({column}) = 'object'" in upgrade_sql


def test_conversation_schema_cleanup_downgrade_preserves_run_metadata_non_null_contract() -> None:
    alter_columns = _collect_downgrade_alter_columns()

    run_metadata_alter = next(
        kwargs for table, column, kwargs in alter_columns if table == "conversation_runs" and column == "extra_metadata"
    )

    assert run_metadata_alter["nullable"] is False
    assert run_metadata_alter["server_default"] is None
