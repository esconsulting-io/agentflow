from __future__ import annotations

import importlib
from typing import Any

import pytest

pytestmark = pytest.mark.unit


class _AutocommitBlock:
    def __init__(self, calls: list[str]) -> None:
        self.calls = calls

    def __enter__(self) -> None:
        self.calls.append("autocommit:enter")

    def __exit__(self, *_args: object) -> None:
        self.calls.append("autocommit:exit")


class _FakeContext:
    def __init__(self, calls: list[str]) -> None:
        self.calls = calls

    def autocommit_block(self) -> _AutocommitBlock:
        return _AutocommitBlock(self.calls)


class _FakeOp:
    def __init__(self) -> None:
        self.calls: list[str] = []
        self.statements: list[str] = []

    def get_context(self) -> _FakeContext:
        return _FakeContext(self.calls)

    def execute(self, statement: Any) -> None:
        self.statements.append(str(statement))


def _load_migration_module():
    return importlib.reload(importlib.import_module("migrations.versions.0115_usage_metrics_indexes"))


def test_usage_metrics_indexes_revision_chain() -> None:
    module = _load_migration_module()

    assert module.revision == "0115_usage_metrics_indexes"
    assert module.down_revision == "0114_agent_lab_trace_phase_payloads"


def test_usage_metrics_indexes_match_dashboard_query_shapes(monkeypatch: pytest.MonkeyPatch) -> None:
    module = _load_migration_module()
    fake_op = _FakeOp()
    monkeypatch.setattr(module, "op", fake_op)

    module.upgrade()

    joined = "\n".join(fake_op.statements)

    assert fake_op.calls == ["autocommit:enter", "autocommit:exit"] * 7
    assert len(fake_op.statements) == 7
    assert "CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_cp_usage_tool_request_started" in joined
    assert "INCLUDE (tool_name, status, duration_ms, completed_at)" in joined
    assert "WHERE part_type = 'tool_request'" in joined
    assert "CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_cp_usage_sub_agent_request_started" in joined
    assert "WHERE part_type = 'sub_agent_request'" in joined
    assert "CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_cp_usage_sub_agent_call_lookup" in joined
    assert "ON conversation_parts (part_type, conversation_id, call_id)" in joined
    assert "WHERE call_id IS NOT NULL" in joined
    assert "CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_cp_usage_parent_child_metrics" in joined
    assert "INCLUDE (id, completed_at, duration_ms)" in joined
    assert "part_type IN ('agent_reasoning', 'agent_text', 'tool_request')" in joined
    assert "CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_cp_usage_root_agent_steps_started" in joined
    assert "INCLUDE (completed_at, duration_ms, feedback, feedback_updated_at)" in joined
    assert "part_type IN ('agent_reasoning', 'agent_text')" in joined
    assert "CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_cp_usage_root_agent_feedback" in joined
    assert "AND feedback IS NOT NULL" in joined
    assert "CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_conversation_runs_usage_started" in joined
    assert "WHERE completed_at IS NOT NULL" in joined


def test_usage_metrics_indexes_downgrade_drops_created_indexes(monkeypatch: pytest.MonkeyPatch) -> None:
    module = _load_migration_module()
    fake_op = _FakeOp()
    monkeypatch.setattr(module, "op", fake_op)

    module.downgrade()

    assert fake_op.calls == ["autocommit:enter", "autocommit:exit"] * 7
    assert fake_op.statements == [
        "DROP INDEX CONCURRENTLY IF EXISTS idx_conversation_runs_usage_started;",
        "DROP INDEX CONCURRENTLY IF EXISTS idx_cp_usage_root_agent_feedback;",
        "DROP INDEX CONCURRENTLY IF EXISTS idx_cp_usage_root_agent_steps_started;",
        "DROP INDEX CONCURRENTLY IF EXISTS idx_cp_usage_parent_child_metrics;",
        "DROP INDEX CONCURRENTLY IF EXISTS idx_cp_usage_sub_agent_call_lookup;",
        "DROP INDEX CONCURRENTLY IF EXISTS idx_cp_usage_sub_agent_request_started;",
        "DROP INDEX CONCURRENTLY IF EXISTS idx_cp_usage_tool_request_started;",
    ]
