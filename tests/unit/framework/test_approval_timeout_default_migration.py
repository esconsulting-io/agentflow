"""Pin the migration from the legacy five-minute approval default."""

from __future__ import annotations

import importlib
from typing import Any

import pytest

pytestmark = pytest.mark.unit


def test_migration_replaces_only_legacy_default_approval_timeouts() -> None:
    module = importlib.reload(importlib.import_module("migrations.versions.0156_default_approvals_never_expire"))
    statements: list[Any] = []

    class _FakeOp:
        def execute(self, statement: object) -> None:
            statements.append(statement)

    module.op = _FakeOp()  # type: ignore[attr-defined]
    try:
        module.upgrade()
    finally:
        module.op = importlib.import_module("alembic").op  # type: ignore[attr-defined]

    assert module.revision == "0156_default_approvals_never_expire"
    assert module.down_revision == "0155_generalized_guardrails"
    assert len(statements) == 3
    tool_sql, assignment_sql, artifact_sql = (str(statement) for statement in statements)
    assert "UPDATE tools" in tool_sql
    assert "configuration->'approval_timeout' = '300'::jsonb" in tool_sql
    assert "configuration #> '{approval_config,timeout_seconds}' = '300'::jsonb" in tool_sql
    assert "jsonb_set" in tool_sql
    assert "'null'::jsonb" in tool_sql
    assert "UPDATE agent_tools" in assignment_sql
    assert "config->'approval_timeout' = '300'::jsonb" in assignment_sql
    assert "UPDATE artifact_instances" in artifact_sql
    assert "artifact_type = 'approval_request'" in artifact_sql
    assert "content - 'session_id'" in artifact_sql
    assert "NOT (state ? 'escalated')" in artifact_sql
