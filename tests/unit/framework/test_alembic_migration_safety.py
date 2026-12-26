"""Focused fail-before-write contracts for consequential historical migrations."""

from __future__ import annotations

import importlib
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import create_engine

from agentflow_core._migration_imports import migration_imports


def _migration(name: str) -> Any:
    return importlib.reload(importlib.import_module(f"agentflow_core.migrations.versions.{name}"))


class _ScalarResult:
    def __init__(self, value: int | bool) -> None:
        self._value = value

    def scalar(self) -> int | bool:
        return self._value


class _AdminAuditConnection:
    def __init__(self, *, dynamic_body_count: int, admin_audit_event_count: int) -> None:
        self.dynamic_body_count = dynamic_body_count
        self.admin_audit_event_count = admin_audit_event_count

    def execute(self, statement: object) -> _ScalarResult:
        count = self.admin_audit_event_count if "admin_audit_events" in str(statement) else self.dynamic_body_count
        return _ScalarResult(count)


class _AdminAuditOp:
    def __init__(self, *, dynamic_body_count: int, admin_audit_event_count: int) -> None:
        self.connection = _AdminAuditConnection(
            dynamic_body_count=dynamic_body_count,
            admin_audit_event_count=admin_audit_event_count,
        )
        self.destructive_calls: list[str] = []

    def get_bind(self) -> _AdminAuditConnection:
        return self.connection

    def get_context(self) -> SimpleNamespace:
        return SimpleNamespace(get_x_argument=lambda **_kwargs: {})

    def __getattr__(self, name: str) -> Any:
        if name.startswith(("drop_", "create_")):
            return lambda *_args, **_kwargs: self.destructive_calls.append(name)
        raise AttributeError(name)


@pytest.mark.parametrize(
    ("dynamic_body_count", "admin_audit_event_count", "error"),
    [
        (1, 0, "dynamic prompt block body overrides"),
        (0, 1, "admin audit events exist"),
    ],
)
def test_admin_audit_downgrade_rejects_data_loss_before_schema_changes(
    monkeypatch: pytest.MonkeyPatch,
    dynamic_body_count: int,
    admin_audit_event_count: int,
    error: str,
) -> None:
    migration = _migration("0097_admin_audit_skill_revisions")
    fake_op = _AdminAuditOp(
        dynamic_body_count=dynamic_body_count,
        admin_audit_event_count=admin_audit_event_count,
    )
    monkeypatch.setattr(migration, "op", fake_op)

    with pytest.raises(RuntimeError, match=error):
        migration.downgrade()

    assert fake_op.destructive_calls == []


@pytest.mark.parametrize(
    ("migration_name", "error"),
    [
        ("0134_collapse_artifact_canvas_display_mode", "cannot be safely reversed"),
        ("0142_migrate_custom_artifact_contract", "cannot be reversed safely"),
    ],
)
def test_irreversible_artifact_downgrades_fail_loudly(migration_name: str, error: str) -> None:
    with pytest.raises(RuntimeError, match=error):
        _migration(migration_name).downgrade()


class _ConnectionOp:
    def __init__(self, connection: Any) -> None:
        self._connection = connection

    def get_bind(self) -> Any:
        return self._connection


def _make_agents_table(connection: Any) -> None:
    connection.exec_driver_sql(
        """
        CREATE TABLE agents (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            is_active BOOLEAN NOT NULL,
            prompt_authority TEXT NOT NULL,
            system_prompt TEXT,
            custom_instructions TEXT
        )
        """
    )


@pytest.mark.parametrize(
    ("authority", "system_prompt", "custom_instructions"),
    [
        ("legacy", None, None),
        ("blocks", "leftover", None),
        ("blocks", None, "leftover"),
    ],
)
def test_prompt_authority_removal_rejects_unmaterialized_active_content(
    monkeypatch: pytest.MonkeyPatch,
    authority: str,
    system_prompt: str | None,
    custom_instructions: str | None,
) -> None:
    migration = _migration("0135_drop_legacy_prompt_authority")
    engine = create_engine("sqlite:///:memory:")
    with engine.begin() as connection:
        _make_agents_table(connection)
        connection.exec_driver_sql(
            "INSERT INTO agents VALUES (?, ?, ?, ?, ?, ?)",
            ("active-agent", "ActiveAgent", 1, authority, system_prompt, custom_instructions),
        )
        monkeypatch.setattr(migration, "op", _ConnectionOp(connection))

        with pytest.raises(RuntimeError, match="un-materialized legacy prompt content"):
            migration._guard_no_unmaterialized_legacy_content()


class _CountBind:
    def __init__(self) -> None:
        self.statements: list[str] = []

    def scalar(self, statement: object) -> int:
        self.statements.append(str(statement))
        return 1


class _GoalDowngradeOp:
    def __init__(self) -> None:
        self.bind = _CountBind()
        self.destructive_calls: list[str] = []

    def get_bind(self) -> _CountBind:
        return self.bind

    def drop_constraint(self, *_args: Any, **_kwargs: Any) -> None:
        self.destructive_calls.append("drop_constraint")


@pytest.mark.parametrize(
    ("migration_name", "event_type", "error"),
    [
        ("0120_goal_deadline_and_journal_events", "journal_updated", "journal_updated rows"),
        ("0121_goal_details_updated_event", "details_updated", "details_updated rows"),
        ("0170_goal_drift_flagged_event", "drift_flagged", "drift_flagged rows"),
    ],
)
def test_goal_event_downgrades_reject_semantic_data_loss(
    monkeypatch: pytest.MonkeyPatch,
    migration_name: str,
    event_type: str,
    error: str,
) -> None:
    migration = _migration(migration_name)
    fake_op = _GoalDowngradeOp()
    monkeypatch.setattr(migration, "op", fake_op)

    with pytest.raises(RuntimeError, match=error):
        migration.downgrade()

    assert len(fake_op.bind.statements) == 1
    assert event_type in fake_op.bind.statements[0]
    assert fake_op.destructive_calls == []


class _ScalarValues:
    def __init__(self, values: list[str]) -> None:
        self._values = values

    def scalars(self) -> _ScalarValues:
        return self

    def all(self) -> list[str]:
        return self._values


def test_mention_trigger_constraint_rejects_unsupported_persisted_values(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    migration = _migration("0144_constrain_mention_triggers")
    created_constraints: list[str] = []
    connection = SimpleNamespace(execute=lambda _statement: _ScalarValues(["!", "@@"]))
    fake_op = SimpleNamespace(
        get_bind=lambda: connection,
        create_check_constraint=lambda *_args, **_kwargs: created_constraints.append("created"),
    )
    monkeypatch.setattr(migration, "op", fake_op)

    with pytest.raises(RuntimeError, match=r"unsupported persisted mention triggers: '!', '@@'"):
        migration.upgrade()

    assert created_constraints == []


class _ProviderDowngradeOp:
    def __init__(self) -> None:
        self.ddl_calls: list[str] = []

    def get_bind(self) -> SimpleNamespace:
        return SimpleNamespace(execute=lambda _statement: _ScalarResult(True))

    def execute(self, _statement: object) -> None:
        self.ddl_calls.append("execute")

    def create_check_constraint(self, *_args: Any, **_kwargs: Any) -> None:
        self.ddl_calls.append("create_check_constraint")


def test_openrouter_downgrade_rejects_incompatible_provider_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    migration = _migration("0107_openrouter_llm_provider_constraint")
    fake_op = _ProviderDowngradeOp()
    monkeypatch.setattr(migration, "op", fake_op)

    with pytest.raises(RuntimeError, match="outside the old openai/anthropic/google/xai allowlist"):
        migration.downgrade()

    assert fake_op.ddl_calls == []


class _PromptRows:
    def __init__(self, rows: list[tuple[object, ...]]) -> None:
        self.rows = rows

    def execute(self, _statement: object) -> _PromptRows:
        return self

    def fetchall(self) -> list[tuple[object, ...]]:
        return self.rows


@migration_imports()
def test_prompt_builder_migration_rejects_invalid_dynamic_bodies() -> None:
    migration = _migration("0131_prompt_builder_authoring")
    bind = _PromptRows(
        [
            ("valid-id", "greeting", "Hello {{ user_name }}"),
            ("broken-id", "broken", "{{ not_a_known_variable }}"),
            ("loops-id", "loops", "{% for x in y %}{{ x }}{% endfor %}"),
        ]
    )

    with pytest.raises(RuntimeError) as exc_info:
        migration._validate_dynamic_prompt_block_bodies(bind)

    message = str(exc_info.value)
    assert "broken (id=broken-id)" in message
    assert "loops (id=loops-id)" in message
    assert "greeting" not in message


class _TraceDowngradeOp:
    def __init__(self) -> None:
        self.destructive_calls: list[str] = []

    def get_bind(self) -> SimpleNamespace:
        return SimpleNamespace(execute=lambda _statement: _ScalarResult(True))

    def drop_constraint(self, *_args: Any, **_kwargs: Any) -> None:
        self.destructive_calls.append("drop_constraint")

    def create_check_constraint(self, *_args: Any, **_kwargs: Any) -> None:
        self.destructive_calls.append("create_check_constraint")


def test_trace_phase_downgrade_rejects_conversation_part_data_loss(monkeypatch: pytest.MonkeyPatch) -> None:
    migration = _migration("0106_trace_phase_part_types")
    fake_op = _TraceDowngradeOp()
    monkeypatch.setattr(migration, "op", fake_op)

    with pytest.raises(RuntimeError, match="trace phase conversation parts exist"):
        migration.downgrade()

    assert fake_op.destructive_calls == []


class _RecordingOp:
    """Records every schema operation a migration issues, by operation and target table."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    def execute(self, statement: object) -> None:
        self.calls.append(("execute", str(statement)))

    def create_table(self, name: str, *_args: object, **_kwargs: object) -> None:
        self.calls.append(("create_table", name))

    def create_index(self, _name: str, table_name: str, *_args: object, **_kwargs: object) -> None:
        self.calls.append(("create_index", table_name))

    def __getattr__(self, name: str) -> Any:
        return lambda *args, **_kwargs: self.calls.append((name, str(args[1] if len(args) > 1 else args[0])))


def test_agent_mcp_migration_only_creates_its_own_tables(monkeypatch: pytest.MonkeyPatch) -> None:
    migration = _migration("0375_agent_mcp_exposures")
    fake_op = _RecordingOp()
    monkeypatch.setattr(migration, "op", fake_op)

    migration.upgrade()

    assert fake_op.calls == [
        ("execute", "SET LOCAL lock_timeout = '5s'"),
        ("create_table", "agent_mcp_exposures"),
        ("create_table", "agent_mcp_grants"),
        ("create_index", "agent_mcp_grants"),
        ("create_index", "agent_mcp_grants"),
        ("create_index", "agent_mcp_grants"),
        ("create_table", "agent_mcp_runs"),
        ("create_index", "agent_mcp_runs"),
    ]
