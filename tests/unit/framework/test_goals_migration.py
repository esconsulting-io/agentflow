from __future__ import annotations

import importlib
from typing import Any

import pytest

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def _load_migration_module() -> Any:
    return importlib.reload(importlib.import_module("migrations.versions.0104_goals_foundation"))


def _load_repair_migration_module() -> Any:
    return importlib.reload(importlib.import_module("migrations.versions.0105_repair_goal_foundation_schema"))


def _load_details_event_migration_module() -> Any:
    return importlib.reload(importlib.import_module("migrations.versions.0121_goal_details_updated_event"))


def _load_deadline_journal_migration_module() -> Any:
    return importlib.reload(importlib.import_module("migrations.versions.0120_goal_deadline_and_journal_events"))


def _load_drift_event_migration_module() -> Any:
    return importlib.reload(importlib.import_module("migrations.versions.0170_goal_drift_flagged_event"))


def _assert_downgrade_refuses_event_type(module: Any, *, event_type: str, error: str) -> None:
    calls: list[tuple[str, Any]] = []

    class _FakeBind:
        def scalar(self, statement: Any) -> int:
            calls.append(("scalar", str(statement)))
            return 1

    class _FakeOp:
        def get_bind(self) -> _FakeBind:
            return _FakeBind()

        def drop_constraint(self, name: str, table_name: str, **kwargs: Any) -> None:
            calls.append(("drop_constraint", (name, table_name, kwargs)))

    module.op = _FakeOp()  # type: ignore[attr-defined]
    try:
        with pytest.raises(RuntimeError, match=error):
            module.downgrade()
    finally:
        module.op = importlib.import_module("alembic").op  # type: ignore[attr-defined]

    assert calls == [
        ("scalar", f"SELECT COUNT(*) FROM goal_events WHERE event_type = '{event_type}'"),
    ]


def test_goals_migration_revision_chain() -> None:
    module = _load_migration_module()

    assert module.revision == "0104_goals_foundation"
    assert module.down_revision == "0104_agent_lab_origin_types"


def test_goals_migration_creates_source_of_truth_tables() -> None:
    module = _load_migration_module()
    calls: list[tuple[str, Any]] = []

    class _FakeOp:
        def drop_constraint(self, name: str, table_name: str, **kwargs: Any) -> None:
            calls.append(("drop_constraint", (name, table_name, kwargs)))

        def create_check_constraint(self, name: str, table_name: str, condition: str) -> None:
            calls.append(("create_check_constraint", (name, table_name, condition)))

        def create_table(self, table_name: str, *columns: Any) -> None:
            calls.append(("create_table", (table_name, columns)))

        def create_index(self, name: str, table_name: str, columns: list[str], **kwargs: Any) -> None:
            calls.append(("create_index", (name, table_name, tuple(columns), kwargs)))

        def drop_index(self, name: str, *, table_name: str) -> None:
            calls.append(("drop_index", (name, table_name)))

        def drop_table(self, table_name: str) -> None:
            calls.append(("drop_table", table_name))

    module.op = _FakeOp()  # type: ignore[attr-defined]
    try:
        module.upgrade()
    finally:
        module.op = importlib.import_module("alembic").op  # type: ignore[attr-defined]

    created_tables = [payload[0] for kind, payload in calls if kind == "create_table"]
    assert created_tables == [
        "goal_runs",
        "goal_criteria",
        "goal_continuations",
        "goal_events",
    ]

    marker_source_constraint = next(
        payload
        for kind, payload in calls
        if kind == "create_check_constraint" and payload[0] == "check_conversation_marker_source_type"
    )
    assert marker_source_constraint[1] == "conversation_markers"
    assert "'goal'" in marker_source_constraint[2]

    goal_runs_columns = {
        column.name
        for kind, payload in calls
        if kind == "create_table" and payload[0] == "goal_runs"
        for column in payload[1]
        if hasattr(column, "name")
    }
    assert "current_status_message" in goal_runs_columns
    assert "archived_at" in goal_runs_columns
    goal_continuations_columns = {
        column.name
        for kind, payload in calls
        if kind == "create_table" and payload[0] == "goal_continuations"
        for column in payload[1]
        if hasattr(column, "name")
    }
    assert {"summary", "workflow_id", "workflow_run_id", "expected_event"}.issubset(goal_continuations_columns)
    goal_events_columns = {
        column.name
        for kind, payload in calls
        if kind == "create_table" and payload[0] == "goal_events"
        for column in payload[1]
        if hasattr(column, "name")
    }
    assert "sequence" in goal_events_columns

    index_calls = [payload for kind, payload in calls if kind == "create_index"]
    active_goal_index = next(
        payload for payload in index_calls if payload[0] == "uq_goal_runs_one_open_per_conversation"
    )
    assert active_goal_index[1:3] == ("goal_runs", ("conversation_id",))
    assert active_goal_index[3]["unique"] is True
    active_goal_predicate = str(active_goal_index[3]["postgresql_where"])
    assert "status IN ('in_progress', 'waiting', 'blocked', 'paused')" in active_goal_predicate
    assert "archived_at IS NULL" in active_goal_predicate

    goal_event_sequence_index = next(payload for payload in index_calls if payload[0] == "uq_goal_events_goal_sequence")
    assert goal_event_sequence_index == (
        "uq_goal_events_goal_sequence",
        "goal_events",
        ("goal_id", "sequence"),
        {"unique": True},
    )

    goal_event_idempotency_index = next(
        payload for payload in index_calls if payload[0] == "uq_goal_events_goal_idempotency_key"
    )
    assert goal_event_idempotency_index[1:3] == ("goal_events", ("goal_id", "idempotency_key"))
    assert goal_event_idempotency_index[3]["unique"] is True
    assert "idempotency_key IS NOT NULL" in str(goal_event_idempotency_index[3]["postgresql_where"])

    active_continuation_index = next(
        payload for payload in index_calls if payload[0] == "uq_goal_continuations_one_active_per_goal_version"
    )
    assert active_continuation_index[1:3] == ("goal_continuations", ("goal_id", "goal_version"))
    assert active_continuation_index[3]["unique"] is True
    assert "status = 'active'" in str(active_continuation_index[3]["postgresql_where"])


def test_goal_repair_migration_updates_pre_release_goal_schema() -> None:
    module = _load_repair_migration_module()
    calls: list[tuple[str, Any]] = []

    class _FakeOp:
        def execute(self, statement: Any) -> None:
            calls.append(("execute", str(statement)))

        def drop_index(self, name: str, *, table_name: str, **kwargs: Any) -> None:
            calls.append(("drop_index", (name, table_name, kwargs)))

        def create_index(self, name: str, table_name: str, columns: list[str], **kwargs: Any) -> None:
            calls.append(("create_index", (name, table_name, tuple(columns), kwargs)))

        def drop_constraint(self, name: str, table_name: str, **kwargs: Any) -> None:
            calls.append(("drop_constraint", (name, table_name, kwargs)))

        def create_check_constraint(self, name: str, table_name: str, condition: str) -> None:
            calls.append(("create_check_constraint", (name, table_name, condition)))

    module.op = _FakeOp()  # type: ignore[attr-defined]
    try:
        module.upgrade()
    finally:
        module.op = importlib.import_module("alembic").op  # type: ignore[attr-defined]

    execute_statements = [payload for kind, payload in calls if kind == "execute"]
    assert any("ADD COLUMN IF NOT EXISTS archived_at" in statement for statement in execute_statements)
    assert any("status = 'waiting' WHERE status = 'needs_user'" in statement for statement in execute_statements)
    assert any(
        "wake_received" in statement and "continuation_requested" in statement for statement in execute_statements
    )

    goal_status_drop_index = calls.index(
        (
            "drop_constraint",
            ("check_goal_runs_status", "goal_runs", {"type_": "check"}),
        )
    )
    goal_status_update_index = next(
        index
        for index, (kind, payload) in enumerate(calls)
        if kind == "execute" and "UPDATE goal_runs SET status = 'waiting'" in payload
    )
    assert goal_status_drop_index < goal_status_update_index

    event_type_drop_index = calls.index(
        (
            "drop_constraint",
            ("check_goal_events_event_type", "goal_events", {"type_": "check"}),
        )
    )
    event_type_update_index = next(
        index
        for index, (kind, payload) in enumerate(calls)
        if kind == "execute" and "continuation_requested" in payload
    )
    assert event_type_drop_index < event_type_update_index

    open_goal_index = next(
        payload
        for kind, payload in calls
        if kind == "create_index" and payload[0] == "uq_goal_runs_one_open_per_conversation"
    )
    assert open_goal_index[1:3] == ("goal_runs", ("conversation_id",))
    assert open_goal_index[3]["unique"] is True
    assert "archived_at IS NULL" in str(open_goal_index[3]["postgresql_where"])
    assert "paused" in str(open_goal_index[3]["postgresql_where"])

    created_constraints = {payload[0]: payload for kind, payload in calls if kind == "create_check_constraint"}
    assert "paused" in created_constraints["check_goal_runs_status"][2]
    assert "needs_user" not in created_constraints["check_goal_runs_status"][2]
    assert "continuation_requested" in created_constraints["check_goal_events_event_type"][2]
    assert "needs_user" not in created_constraints["check_goal_events_status_values"][2]


def test_goal_details_event_downgrade_refuses_semantic_data_loss() -> None:
    module = _load_details_event_migration_module()

    _assert_downgrade_refuses_event_type(module, event_type="details_updated", error="details_updated rows")


def test_goal_journal_event_downgrade_refuses_semantic_data_loss() -> None:
    module = _load_deadline_journal_migration_module()

    _assert_downgrade_refuses_event_type(module, event_type="journal_updated", error="journal_updated rows")


def test_goal_drift_event_migration_and_downgrade_guard() -> None:
    module = _load_drift_event_migration_module()
    calls: list[tuple[str, Any]] = []

    class _FakeOp:
        def drop_constraint(self, name: str, table_name: str, **kwargs: Any) -> None:
            calls.append(("drop_constraint", (name, table_name, kwargs)))

        def create_check_constraint(self, name: str, table_name: str, condition: str) -> None:
            calls.append(("create_check_constraint", (name, table_name, condition)))

    assert module.revision == "0170_goal_drift_flagged_event"
    assert module.down_revision == "0169_batch_job_claim_fencing"
    module.op = _FakeOp()  # type: ignore[attr-defined]
    try:
        module.upgrade()
    finally:
        module.op = importlib.import_module("alembic").op  # type: ignore[attr-defined]

    assert calls[0] == (
        "drop_constraint",
        ("check_goal_events_event_type", "goal_events", {"type_": "check"}),
    )
    assert calls[1][0] == "create_check_constraint"
    assert calls[1][1][:2] == ("check_goal_events_event_type", "goal_events")
    assert "'drift_flagged'" in calls[1][1][2]
    _assert_downgrade_refuses_event_type(module, event_type="drift_flagged", error="drift_flagged rows")
