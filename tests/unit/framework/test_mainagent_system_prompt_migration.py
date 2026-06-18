"""Pin the MainAgent system_prompt cleanup migration."""

from __future__ import annotations

import importlib
from typing import Any

from sqlalchemy import create_engine


def _load_migration_module():
    return importlib.reload(importlib.import_module("migrations.versions.0103_clear_mainagent_system_prompt_override"))


class _ConnectionOp:
    def __init__(self, conn: Any) -> None:
        self._conn = conn

    def get_bind(self) -> Any:
        return self._conn


class _FailingConnection:
    def exec_driver_sql(self, _sql: str) -> None:
        raise RuntimeError("database unavailable")


def test_mainagent_system_prompt_cleanup_migration_revision_chain() -> None:
    module = _load_migration_module()

    assert module.revision == "0103_clear_mainagent_system_prompt_override"
    assert module.down_revision == "0102_scheduled_jobs_unique_type"


def test_upgrade_clears_only_stale_system_mainagent_prompt(monkeypatch) -> None:
    module = _load_migration_module()
    info_calls: list[tuple[Any, ...]] = []
    engine = create_engine("sqlite:///:memory:")

    monkeypatch.setattr(module.logger, "info", lambda *args: info_calls.append(args))

    with engine.begin() as conn:
        conn.exec_driver_sql(
            """
            CREATE TABLE agents (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                is_system_agent BOOLEAN NOT NULL,
                system_prompt TEXT,
                updated_at TEXT
            )
            """
        )
        conn.exec_driver_sql(
            """
            INSERT INTO agents (id, name, is_system_agent, system_prompt, updated_at)
            VALUES
                ('system-main-stale', 'MainAgent', 1, 'legacy prompt', 'old-main'),
                ('system-main-uppercase', 'MAINAGENT', 1, 'legacy uppercase prompt', 'old-uppercase'),
                ('system-main-clean', 'MainAgent', 1, NULL, 'old-clean'),
                ('user-main-stale', 'MainAgent', 0, 'user prompt', 'old-user'),
                ('system-other-stale', 'ResearchAgent', 1, 'other prompt', 'old-other')
            """
        )

        module.op = _ConnectionOp(conn)  # type: ignore[attr-defined]
        try:
            module.upgrade()
        finally:
            module.op = importlib.import_module("alembic").op  # type: ignore[attr-defined]

        rows = {
            row["id"]: row
            for row in conn.exec_driver_sql(
                """
                SELECT id, name, is_system_agent, system_prompt, updated_at
                FROM agents
                ORDER BY id
                """
            )
            .mappings()
            .all()
        }

    assert rows["system-main-stale"]["system_prompt"] is None
    assert rows["system-main-stale"]["updated_at"] != "old-main"
    assert rows["system-main-uppercase"]["system_prompt"] is None
    assert rows["system-main-uppercase"]["updated_at"] != "old-uppercase"
    assert rows["system-main-clean"]["system_prompt"] is None
    assert rows["system-main-clean"]["updated_at"] == "old-clean"
    assert rows["user-main-stale"]["system_prompt"] == "user prompt"
    assert rows["user-main-stale"]["updated_at"] == "old-user"
    assert rows["system-other-stale"]["system_prompt"] == "other prompt"
    assert rows["system-other-stale"]["updated_at"] == "old-other"
    assert info_calls == [("Cleared %s legacy MainAgent system_prompt override row(s)", 2)]


def test_upgrade_logs_context_before_reraising_sql_failure(monkeypatch) -> None:
    module = _load_migration_module()
    exception_calls: list[tuple[Any, ...]] = []

    monkeypatch.setattr(module.logger, "exception", lambda *args: exception_calls.append(args))
    module.op = _ConnectionOp(_FailingConnection())  # type: ignore[attr-defined]
    try:
        try:
            module.upgrade()
        except RuntimeError as exc:
            assert str(exc) == "database unavailable"
        else:
            raise AssertionError("Expected migration failure to be reraised")
    finally:
        module.op = importlib.import_module("alembic").op  # type: ignore[attr-defined]

    assert exception_calls == [("Failed to clear legacy MainAgent system_prompt override rows",)]
