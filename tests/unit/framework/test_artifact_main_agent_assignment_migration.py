"""Pin the MainAgent artifact assignment backfill migration."""

from __future__ import annotations

import importlib
from typing import Any

import pytest

pytestmark = pytest.mark.unit


def _load_migration_module():
    return importlib.reload(importlib.import_module("migrations.versions.0092_assign_artifacts_to_main_agent"))


class _FakeResult:
    def __init__(self, rowcount: int) -> None:
        self.rowcount = rowcount


class _FakeBind:
    def __init__(self, statements: list[Any], *, rowcount: int) -> None:
        self._statements = statements
        self._rowcount = rowcount

    def execute(self, statement: object) -> _FakeResult:
        self._statements.append(statement)
        return _FakeResult(self._rowcount)


class _FakeOp:
    def __init__(self, statements: list[Any], *, rowcount: int = 7) -> None:
        self._bind = _FakeBind(statements, rowcount=rowcount)

    def get_bind(self) -> _FakeBind:
        return self._bind


class _FailingSpecialistBind(_FakeBind):
    def execute(self, statement: object) -> _FakeResult:
        self._statements.append(statement)
        if "artifact_type.name = ANY(:artifact_names)" in str(statement):
            raise RuntimeError("specialist assignment failed")
        return _FakeResult(self._rowcount)


class _FailingSpecialistOp:
    def __init__(self, statements: list[Any]) -> None:
        self._bind = _FailingSpecialistBind(statements, rowcount=7)

    def get_bind(self) -> _FailingSpecialistBind:
        return self._bind


def test_main_agent_assignment_migration_revision_chain() -> None:
    module = _load_migration_module()

    assert module.revision == "0092_assign_artifacts_to_main_agent"
    assert module.down_revision == "0091_retire_legacy_model_panel_artifacts"
    assert "tenant bootstrap replays artifact default-agent grants" in module.__doc__


def test_main_agent_assignment_migration_backfills_main_and_specialist_artifacts() -> None:
    module = _load_migration_module()
    statements: list[Any] = []

    module.op = _FakeOp(statements)  # type: ignore[attr-defined]

    try:
        module.upgrade()
    finally:
        module.op = importlib.import_module("alembic").op  # type: ignore[attr-defined]

    assert len(statements) == 6
    main_agent_sql = str(statements[0])
    upgrade_sql = "\n".join(str(statement) for statement in statements)
    assert "INSERT INTO agent_artifacts" in upgrade_sql
    assert "CROSS JOIN artifacts artifact_type" in main_agent_sql
    assert "main_agent.name = 'MainAgent'" in main_agent_sql
    assert "main_agent.is_system_agent = true" in main_agent_sql
    assert "main_agent.is_active = true" in main_agent_sql
    assert "artifact_type.is_active = true" in main_agent_sql
    assert "artifact_type.created_by_user_id IS NULL" in main_agent_sql
    assert "artifact_type.created_by_user_id IS NULL" in upgrade_sql
    assert "artifact_type.name = ANY(:artifact_names)" in upgrade_sql
    assert "ON CONFLICT (agent_id, artifact_id) DO UPDATE" in upgrade_sql
    assert "ON CONFLICT ON CONSTRAINT agent_artifacts_pkey DO UPDATE" not in upgrade_sql
    assert "is_active = true" in upgrade_sql

    specialist_bindings = [
        (
            getattr(statement, "_bindparams", {}).get("agent_name").value,
            tuple(getattr(statement, "_bindparams", {}).get("artifact_names").value),
            isinstance(getattr(statement, "_bindparams", {}).get("artifact_names").type, module.postgresql.ARRAY),
        )
        for statement in statements
        if "agent_name" in getattr(statement, "_bindparams", {})
    ]
    assert specialist_bindings == [
        ("EmailsAgent", ("draft_email",), True),
        ("MeetingsAgent", ("calendar", "draft_meeting_invite"), True),
        ("RecordsAgent", ("records_table",), True),
        ("SnowflakeAgent", ("warehouse_query_result",), True),
        ("TasksAgent", ("tasks_table",), True),
    ]


def test_main_agent_assignment_migration_logs_fresh_bootstrap_zero_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    module = _load_migration_module()
    statements: list[Any] = []
    warnings: list[str] = []

    module.op = _FakeOp(statements, rowcount=0)  # type: ignore[attr-defined]
    monkeypatch.setattr(module.logger, "warning", warnings.append)

    try:
        module._assign_all_active_system_artifacts_to_main_agent()
    finally:
        module.op = importlib.import_module("alembic").op  # type: ignore[attr-defined]

    assert len(statements) == 1
    assert warnings == [
        "MainAgent artifact backfill affected zero rows; this is expected on fresh databases before "
        "tenant bootstrap registers system agents, and bootstrap replays default artifact grants."
    ]


def test_main_agent_assignment_migration_logs_specialist_zero_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    module = _load_migration_module()
    statements: list[Any] = []
    warnings: list[str] = []

    module.op = _FakeOp(statements, rowcount=0)  # type: ignore[attr-defined]
    monkeypatch.setattr(module.logger, "warning", warnings.append)

    try:
        module._assign_named_artifacts_to_agent("EmailsAgent", ("draft_email",))
    finally:
        module.op = importlib.import_module("alembic").op  # type: ignore[attr-defined]

    assert len(statements) == 1
    assert warnings == [
        "EmailsAgent artifact backfill affected zero rows for ('draft_email',); this is expected on fresh "
        "databases before tenant bootstrap, but existing tenants should verify the system agent and artifact "
        "catalog rows exist."
    ]


def test_main_agent_assignment_migration_logs_specialist_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    module = _load_migration_module()
    statements: list[Any] = []
    exceptions: list[str] = []

    module.op = _FailingSpecialistOp(statements)  # type: ignore[attr-defined]
    monkeypatch.setattr(module.logger, "exception", exceptions.append)

    try:
        with pytest.raises(RuntimeError, match="specialist assignment failed"):
            module.upgrade()
    finally:
        module.op = importlib.import_module("alembic").op  # type: ignore[attr-defined]

    assert len(statements) == 2
    assert exceptions == [
        "Failed to assign default artifacts to EmailsAgent; rolling back 0092_assign_artifacts_to_main_agent"
    ]


def test_main_agent_assignment_migration_downgrade_removes_backfilled_links() -> None:
    module = _load_migration_module()
    statements: list[Any] = []

    module.op = _FakeOp(statements)  # type: ignore[attr-defined]

    try:
        module.downgrade()
    finally:
        module.op = importlib.import_module("alembic").op  # type: ignore[attr-defined]

    assert len(statements) == 6
    downgrade_sql = "\n".join(str(statement) for statement in statements)
    assert "UPDATE agent_artifacts agent_artifact" in downgrade_sql
    assert "SET is_active = false" in downgrade_sql
    assert "main_agent.name = 'MainAgent'" in str(statements[0])
    assert "artifact_type.created_by_user_id IS NULL" in downgrade_sql
    assert "artifact_type.name = ANY(:artifact_names)" in downgrade_sql

    specialist_bindings = [
        (
            getattr(statement, "_bindparams", {}).get("agent_name").value,
            tuple(getattr(statement, "_bindparams", {}).get("artifact_names").value),
            isinstance(getattr(statement, "_bindparams", {}).get("artifact_names").type, module.postgresql.ARRAY),
        )
        for statement in statements
        if "agent_name" in getattr(statement, "_bindparams", {})
    ]
    assert specialist_bindings == [
        ("EmailsAgent", ("draft_email",), True),
        ("MeetingsAgent", ("calendar", "draft_meeting_invite"), True),
        ("RecordsAgent", ("records_table",), True),
        ("SnowflakeAgent", ("warehouse_query_result",), True),
        ("TasksAgent", ("tasks_table",), True),
    ]
