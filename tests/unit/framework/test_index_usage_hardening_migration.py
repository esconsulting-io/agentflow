from __future__ import annotations

import importlib
from typing import Any

import pytest

pytestmark = pytest.mark.unit


class _AutocommitBlock:
    def __init__(self, events: list[str]) -> None:
        self.events = events

    def __enter__(self) -> None:
        self.events.append("autocommit:enter")

    def __exit__(self, *_args: object) -> None:
        self.events.append("autocommit:exit")


class _FakeContext:
    def __init__(self, events: list[str]) -> None:
        self.events = events

    def autocommit_block(self) -> _AutocommitBlock:
        return _AutocommitBlock(self.events)


class _FakeOp:
    def __init__(self) -> None:
        self.events: list[str] = []
        self.statements: list[str] = []

    def get_context(self) -> _FakeContext:
        return _FakeContext(self.events)

    def execute(self, statement: Any) -> None:
        self.statements.append(str(statement))


def _load_migration_module():
    return importlib.reload(importlib.import_module("migrations.versions.0146_index_usage_hardening"))


def test_index_usage_hardening_extends_current_head() -> None:
    module = _load_migration_module()

    assert module.revision == "0146_index_usage_hardening"
    assert module.down_revision == "0145_knowledge_base_availability"


def test_upgrade_requires_replacements_and_uses_concurrent_index_ddl(monkeypatch: pytest.MonkeyPatch) -> None:
    module = _load_migration_module()
    fake_op = _FakeOp()
    monkeypatch.setattr(module, "op", fake_op)

    module.upgrade()

    assert fake_op.events == ["autocommit:enter", "autocommit:exit"]
    assert "exact valid replacements missing" in fake_op.statements[0]
    assert "index_metadata.indisvalid" in fake_op.statements[0]
    assert "index_metadata.indisready" in fake_op.statements[0]
    assert "index_metadata.indisunique = replacement.expected_unique" in fake_op.statements[0]
    assert "array_agg(attribute.attname::text ORDER BY index_key.ordinality)" in fake_op.statements[0]
    assert "replacement.expected_columns" in fake_op.statements[0]
    assert (
        "CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_scheduled_job_executions_active_started" in fake_op.statements[1]
    )
    assert "ON scheduled_job_executions (tenant_id, status, started_at)" in fake_op.statements[1]
    assert "WHERE status IN ('queued', 'running')" in fake_op.statements[1]
    assert set(fake_op.statements[2:]) == {
        f"DROP INDEX CONCURRENTLY IF EXISTS {index_name};" for index_name in module._REDUNDANT_INDEXES
    }
    assert "idx_skills_tags" not in "\n".join(fake_op.statements)


def test_downgrade_restores_removed_indexes_concurrently(monkeypatch: pytest.MonkeyPatch) -> None:
    module = _load_migration_module()
    fake_op = _FakeOp()
    monkeypatch.setattr(module, "op", fake_op)

    module.downgrade()

    assert fake_op.events == ["autocommit:enter", "autocommit:exit"]
    assert fake_op.statements[:-1] == list(module._DOWNGRADE_INDEXES)
    assert len(module._DOWNGRADE_INDEXES) == len(module._REDUNDANT_INDEXES)
    assert all(
        any(index_name in statement for statement in module._DOWNGRADE_INDEXES)
        for index_name in module._REDUNDANT_INDEXES
    )
    assert all("CREATE" in statement and "CONCURRENTLY" in statement for statement in fake_op.statements[:-1])
    assert fake_op.statements[-1] == ("DROP INDEX CONCURRENTLY IF EXISTS idx_scheduled_job_executions_active_started;")
