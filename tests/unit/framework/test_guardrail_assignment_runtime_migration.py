from __future__ import annotations

import importlib
from typing import Any

import pytest
from sqlalchemy import create_engine, text

from framework.database.migration_models import GuardrailModel

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def _record_actions(direction: str) -> list[tuple[str, Any]]:
    migration = importlib.reload(importlib.import_module("migrations.versions.0158_guardrail_assignment_owns_runtime"))
    actions: list[tuple[str, Any]] = []

    class _FakeOp:
        def create_table(self, name: str, *columns: Any) -> None:
            actions.append(("create_table", (name, columns)))

        def execute(self, statement: object) -> None:
            actions.append(("execute", str(statement)))

        def drop_table(self, name: str) -> None:
            actions.append(("drop_table", name))

    original_op = migration.op
    migration.op = _FakeOp()  # type: ignore[assignment]
    try:
        getattr(migration, direction)()
    finally:
        migration.op = original_op

    return actions


def test_upgrade_translates_effective_runtime_state_and_retains_legacy_columns() -> None:
    actions = _record_actions("upgrade")
    catalog_insert_sql, assignment_insert_sql, assignment_sql, customization_sql, normalization_sql = [
        payload for action, payload in actions if action == "execute"
    ]

    assert "enabled = false OR default_enabled = false" in catalog_insert_sql
    assert "guardrail.enabled = false" in assignment_insert_sql
    assert "CURRENT_TIMESTAMP" in assignment_insert_sql
    assert "updated_at = migrated.deactivated_at" in assignment_sql
    assert "assignment.assignment_source" not in assignment_sql
    assert "guardrail.default_enabled" not in assignment_sql
    assert "policy IS DISTINCT FROM default_policy" in customization_sql
    assert "cadence IS DISTINCT FROM default_cadence" in customization_sql
    assert "guardrail.is_custom IS DISTINCT FROM" in customization_sql
    assert "SET enabled = true, default_enabled = true" in normalization_sql
    assert any(
        action == "create_table" and payload[0] == "guardrail_assignment_runtime_backfill"
        for action, payload in actions
    )
    assert any(
        action == "create_table" and payload[0] == "guardrail_runtime_catalog_backfill" for action, payload in actions
    )
    assert all(action != "drop_column" for action, _payload in actions)
    assert "enabled" in GuardrailModel.__table__.c
    assert "default_enabled" in GuardrailModel.__table__.c


def test_upgrade_preserves_the_legacy_effective_state_for_every_assignment_source() -> None:
    statements = [payload for action, payload in _record_actions("upgrade") if action == "execute"]
    catalog_insert_sql, assignment_insert_sql, assignment_sql, _customization_sql, normalization_sql = statements
    engine = create_engine("sqlite+pysqlite:///:memory:")
    with engine.begin() as connection:
        connection.execute(
            text(
                """
                CREATE TABLE guardrails (
                    id TEXT PRIMARY KEY,
                    enabled BOOLEAN NOT NULL,
                    default_enabled BOOLEAN NOT NULL,
                    available_in_catalog BOOLEAN NOT NULL
                )
                """
            )
        )
        connection.execute(
            text(
                """
                CREATE TABLE agent_guardrails (
                    agent_id TEXT NOT NULL,
                    guardrail_id TEXT NOT NULL,
                    assignment_source TEXT NOT NULL,
                    is_active BOOLEAN NOT NULL,
                    updated_at TIMESTAMP
                )
                """
            )
        )
        connection.execute(
            text(
                """
                INSERT INTO guardrails
                    (id, enabled, default_enabled, available_in_catalog)
                VALUES
                    ('tenant-disabled', false, true, true),
                    ('default-disabled', false, false, true),
                    ('manually-enabled', true, false, true),
                    ('unavailable-active', true, true, false)
                """
            )
        )
        connection.execute(
            text(
                """
                INSERT INTO agent_guardrails
                    (agent_id, guardrail_id, assignment_source, is_active)
                VALUES
                    ('a1', 'tenant-disabled', 'system_default', true),
                    ('a2', 'tenant-disabled', 'user', true),
                    ('a1', 'default-disabled', 'user', true),
                    ('a1', 'manually-enabled', 'user', true),
                    ('a1', 'unavailable-active', 'user', true)
                """
            )
        )
        connection.execute(
            text(
                """
                CREATE TABLE guardrail_runtime_catalog_backfill (
                    guardrail_id TEXT PRIMARY KEY,
                    enabled BOOLEAN NOT NULL,
                    default_enabled BOOLEAN NOT NULL
                )
                """
            )
        )
        connection.execute(
            text(
                """
                CREATE TABLE guardrail_assignment_runtime_backfill (
                    agent_id TEXT NOT NULL,
                    guardrail_id TEXT NOT NULL,
                    deactivated_at TIMESTAMP NOT NULL,
                    PRIMARY KEY (agent_id, guardrail_id)
                )
                """
            )
        )

        connection.execute(text(catalog_insert_sql))
        connection.execute(text(assignment_insert_sql))
        connection.execute(text(assignment_sql))
        connection.execute(text(normalization_sql))
        states = dict(
            connection.execute(text("SELECT agent_id || ':' || guardrail_id, is_active FROM agent_guardrails")).all()
        )
        legacy_states = dict(connection.execute(text("SELECT id, enabled FROM guardrails")).all())

    assert states == {
        "a1:tenant-disabled": 0,
        "a2:tenant-disabled": 0,
        "a1:default-disabled": 0,
        "a1:manually-enabled": 1,
        "a1:unavailable-active": 1,
    }
    assert set(legacy_states.values()) == {1}


def test_upgrade_removes_enabled_only_customization() -> None:
    customization_sql = next(
        payload for action, payload in _record_actions("upgrade") if action == "execute" and "SET is_custom" in payload
    )
    engine = create_engine("sqlite+pysqlite:///:memory:")
    with engine.begin() as connection:
        connection.execute(
            text(
                """
                CREATE TABLE guardrails (
                    id TEXT PRIMARY KEY,
                    policy TEXT,
                    default_policy TEXT,
                    model TEXT,
                    default_model TEXT,
                    replacement_message TEXT NOT NULL,
                    default_replacement_message TEXT NOT NULL,
                    config TEXT NOT NULL,
                    default_config TEXT NOT NULL,
                    cadence TEXT NOT NULL,
                    default_cadence TEXT NOT NULL,
                    is_custom BOOLEAN NOT NULL,
                    updated_at TIMESTAMP NOT NULL
                )
                """
            )
        )
        connection.execute(
            text(
                """
                INSERT INTO guardrails VALUES
                    (
                        'enabled-only', 'p', 'p', 'm', 'm', 'r', 'r',
                        '{}', '{}', 'every_turn', 'every_turn', true,
                        '2026-01-01 00:00:00'
                    ),
                    (
                        'policy-custom', 'custom', 'p', 'm', 'm', 'r', 'r',
                        '{}', '{}', 'every_turn', 'every_turn', true,
                        '2026-01-02 00:00:00'
                    )
                """
            )
        )
        connection.execute(text(customization_sql))
        rows = {
            row.id: (row.is_custom, str(row.updated_at))
            for row in connection.execute(text("SELECT id, is_custom, updated_at FROM guardrails"))
        }

    assert rows["enabled-only"][0] == 0
    assert rows["enabled-only"][1] != "2026-01-01 00:00:00"
    assert rows["policy-custom"] == (1, "2026-01-02 00:00:00")


def test_downgrade_restores_only_assignments_changed_by_upgrade() -> None:
    actions = _record_actions("downgrade")
    catalog_sql, assignment_sql = [payload for action, payload in actions if action == "execute"]

    assert "guardrail_runtime_catalog_backfill" in catalog_sql
    assert "ELSE migrated.enabled" in catalog_sql
    assert "IS DISTINCT FROM migrated.default_enabled" in catalog_sql
    assert "current_assignment.is_active = true" in catalog_sql
    assert "guardrail_assignment_runtime_backfill" in assignment_sql
    assert "assignment.updated_at = migrated.deactivated_at" in assignment_sql
    assert "NOT EXISTS" in assignment_sql
    assert (
        "drop_table",
        "guardrail_assignment_runtime_backfill",
    ) in actions
    assert (
        "drop_table",
        "guardrail_runtime_catalog_backfill",
    ) in actions


def test_upgrade_then_downgrade_restores_legacy_runtime_state() -> None:
    upgrade_sql = [payload for action, payload in _record_actions("upgrade") if action == "execute"]
    downgrade_sql = [payload for action, payload in _record_actions("downgrade") if action == "execute"]
    engine = create_engine("sqlite+pysqlite:///:memory:")
    with engine.begin() as connection:
        connection.execute(
            text(
                """
                CREATE TABLE guardrails (
                    id TEXT PRIMARY KEY,
                    enabled BOOLEAN NOT NULL,
                    default_enabled BOOLEAN NOT NULL,
                    policy TEXT,
                    default_policy TEXT,
                    model TEXT,
                    default_model TEXT,
                    replacement_message TEXT NOT NULL,
                    default_replacement_message TEXT NOT NULL,
                    config TEXT NOT NULL,
                    default_config TEXT NOT NULL,
                    cadence TEXT NOT NULL,
                    default_cadence TEXT NOT NULL,
                    is_custom BOOLEAN NOT NULL,
                    updated_at TIMESTAMP NOT NULL
                )
                """
            )
        )
        connection.execute(
            text(
                """
                CREATE TABLE agent_guardrails (
                    agent_id TEXT NOT NULL,
                    guardrail_id TEXT NOT NULL,
                    is_active BOOLEAN NOT NULL,
                    updated_at TIMESTAMP,
                    PRIMARY KEY (agent_id, guardrail_id)
                )
                """
            )
        )
        connection.execute(
            text(
                """
                CREATE TABLE guardrail_runtime_catalog_backfill (
                    guardrail_id TEXT PRIMARY KEY,
                    enabled BOOLEAN NOT NULL,
                    default_enabled BOOLEAN NOT NULL
                )
                """
            )
        )
        connection.execute(
            text(
                """
                CREATE TABLE guardrail_assignment_runtime_backfill (
                    agent_id TEXT NOT NULL,
                    guardrail_id TEXT NOT NULL,
                    deactivated_at TIMESTAMP NOT NULL,
                    PRIMARY KEY (agent_id, guardrail_id)
                )
                """
            )
        )
        connection.execute(
            text(
                """
                INSERT INTO guardrails VALUES
                    (
                        'disabled-assigned', false, true, 'p', 'p', 'm', 'm',
                        'r', 'r', '{}', '{}', 'every_turn', 'every_turn', true,
                        '2026-01-01 00:00:00'
                    ),
                    (
                        'disabled-unassigned', false, false, 'p', 'p', 'm', 'm',
                        'r', 'r', '{}', '{}', 'every_turn', 'every_turn', false,
                        '2026-01-02 00:00:00'
                    ),
                    (
                        'disabled-mutated', false, true, 'p', 'p', 'm', 'm',
                        'r', 'r', '{}', '{}', 'every_turn', 'every_turn', true,
                        '2026-01-02 00:00:00'
                    ),
                    (
                        'enabled-custom-default', true, false, 'p', 'p', 'm', 'm',
                        'r', 'r', '{}', '{}', 'every_turn', 'every_turn', true,
                        '2026-01-03 00:00:00'
                    )
                """
            )
        )
        connection.execute(
            text(
                """
                INSERT INTO agent_guardrails VALUES
                    ('restore-me', 'disabled-assigned', true, '2026-01-01 00:00:00'),
                    ('user-removed', 'disabled-assigned', true, '2026-01-01 00:00:00'),
                    ('old-muted', 'disabled-mutated', true, '2026-01-01 00:00:00')
                """
            )
        )

        for statement in upgrade_sql:
            connection.execute(text(statement))

        connection.execute(
            text(
                """
                UPDATE agent_guardrails
                SET updated_at = '2026-07-25 00:00:00'
                WHERE agent_id = 'user-removed'
                """
            )
        )
        connection.execute(
            text(
                """
                INSERT INTO agent_guardrails VALUES
                    ('new-active', 'disabled-mutated', true, '2026-07-25 00:00:00')
                """
            )
        )

        for statement in downgrade_sql:
            connection.execute(text(statement))

        guardrails = {
            row.id: (row.enabled, row.default_enabled, row.is_custom)
            for row in connection.execute(text("SELECT id, enabled, default_enabled, is_custom FROM guardrails"))
        }
        assignments = dict(connection.execute(text("SELECT agent_id, is_active FROM agent_guardrails")).all())

    assert guardrails == {
        "disabled-assigned": (0, 1, 1),
        "disabled-unassigned": (0, 0, 0),
        "disabled-mutated": (1, 1, 0),
        "enabled-custom-default": (1, 0, 1),
    }
    assert assignments == {
        "restore-me": 1,
        "user-removed": 0,
        "old-muted": 0,
        "new-active": 1,
    }
