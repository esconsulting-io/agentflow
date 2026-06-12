"""Pin the safety checks in migration 0096."""

from __future__ import annotations

import importlib

import pytest


class _ScalarResult:
    def __init__(self, value: int) -> None:
        self.value = value

    def scalar(self) -> int:
        return self.value


class _FakeConnection:
    def __init__(self, dynamic_body_count: int, admin_audit_event_count: int) -> None:
        self.dynamic_body_count = dynamic_body_count
        self.admin_audit_event_count = admin_audit_event_count
        self.statements: list[str] = []

    def execute(self, statement):
        statement_text = str(statement)
        self.statements.append(statement_text)
        if "admin_audit_events" in statement_text:
            return _ScalarResult(self.admin_audit_event_count)
        return _ScalarResult(self.dynamic_body_count)


class _FakeMigrationContext:
    def __init__(self, x_arguments: dict[str, str] | None = None) -> None:
        self.x_arguments = x_arguments or {}

    def get_x_argument(self, *, as_dictionary: bool):
        assert as_dictionary is True
        return self.x_arguments


class _FakeOp:
    def __init__(
        self,
        dynamic_body_count: int,
        admin_audit_event_count: int = 0,
        x_arguments: dict[str, str] | None = None,
    ) -> None:
        self.connection = _FakeConnection(dynamic_body_count, admin_audit_event_count)
        self.context = _FakeMigrationContext(x_arguments)
        self.calls: list[str] = []

    def get_bind(self) -> _FakeConnection:
        return self.connection

    def get_context(self) -> _FakeMigrationContext:
        return self.context

    def drop_index(self, name: str, **_kwargs) -> None:
        self.calls.append(f"drop_index:{name}")

    def drop_table(self, name: str) -> None:
        self.calls.append(f"drop_table:{name}")

    def drop_constraint(self, name: str, *_args, **_kwargs) -> None:
        self.calls.append(f"drop_constraint:{name}")

    def create_check_constraint(self, name: str, *_args, **_kwargs) -> None:
        self.calls.append(f"create_check_constraint:{name}")

    def drop_column(self, table_name: str, column_name: str) -> None:
        self.calls.append(f"drop_column:{table_name}.{column_name}")

    def execute(self, statement) -> None:
        self.calls.append(f"execute:{statement}")


def _load_migration_module():
    return importlib.reload(importlib.import_module("migrations.versions.0097_admin_audit_skill_revisions"))


def test_admin_audit_skill_revisions_migration_revision_chain() -> None:
    module = _load_migration_module()

    assert module.revision == "0097_admin_audit_skill_revisions"
    assert module.down_revision == "0096_latency_indexes"


def test_downgrade_rejects_dynamic_prompt_body_overrides_before_schema_changes() -> None:
    module = _load_migration_module()
    fake_op = _FakeOp(dynamic_body_count=2)

    try:
        module.op = fake_op
        with pytest.raises(RuntimeError, match="dynamic prompt block body overrides"):
            module.downgrade()
    finally:
        module.op = importlib.import_module("alembic").op

    assert fake_op.calls == []
    assert "block_type = 'dynamic'" in fake_op.connection.statements[0]


def test_downgrade_rejects_existing_admin_audit_events_without_explicit_override() -> None:
    module = _load_migration_module()
    fake_op = _FakeOp(dynamic_body_count=0, admin_audit_event_count=1)

    try:
        module.op = fake_op
        with pytest.raises(RuntimeError, match="admin audit events exist"):
            module.downgrade()
    finally:
        module.op = importlib.import_module("alembic").op

    assert fake_op.calls == []
    assert "admin_audit_events" in fake_op.connection.statements[1]


def test_downgrade_drops_admin_audit_events_only_with_explicit_override() -> None:
    module = _load_migration_module()
    fake_op = _FakeOp(
        dynamic_body_count=0,
        admin_audit_event_count=1,
        x_arguments={"drop_admin_audit_events": "true"},
    )

    try:
        module.op = fake_op
        module.downgrade()
    finally:
        module.op = importlib.import_module("alembic").op

    assert fake_op.calls[:4] == [
        "drop_index:idx_admin_audit_events_action",
        "drop_index:idx_admin_audit_events_resource",
        "drop_index:idx_admin_audit_events_created_at",
        "drop_table:admin_audit_events",
    ]
