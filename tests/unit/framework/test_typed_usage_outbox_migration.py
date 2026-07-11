"""Pin the strict legacy usage-outbox backfill contract."""

from __future__ import annotations

import contextlib
import importlib
from typing import Any

import pytest

pytestmark = pytest.mark.unit


class _FakeOp:
    def __init__(self) -> None:
        self.statements: list[str] = []

    def add_column(self, table: str, column: Any) -> None:
        self.statements.append(f"ADD COLUMN {table}.{column.name}")

    def execute(self, statement: object) -> None:
        self.statements.append(str(statement))

    def get_context(self) -> _FakeOp:
        return self

    @contextlib.contextmanager
    def autocommit_block(self):
        yield

    def drop_index(self, name: str) -> None:
        self.statements.append(f"DROP INDEX {name}")

    def drop_column(self, table: str, name: str) -> None:
        self.statements.append(f"DROP COLUMN {table}.{name}")


def test_typed_usage_outbox_migration_rejects_malformed_legacy_accounting() -> None:
    module = importlib.reload(importlib.import_module("migrations.versions.0124_typed_usage_outbox"))
    fake_op = _FakeOp()
    module.op = fake_op  # type: ignore[attr-defined]

    try:
        module.upgrade()
    finally:
        module.op = importlib.import_module("alembic").op  # type: ignore[attr-defined]

    upgrade_sql = "\n".join(fake_op.statements)
    assert module.revision == "0124_typed_usage_outbox"
    assert module.down_revision == "0123_scheduled_wakeup_principal_identity"
    assert "RAISE EXCEPTION" in upgrade_sql
    assert "agentflow_usage_cost" in upgrade_sql
    assert "IS DISTINCT FROM 'number'" in upgrade_sql
    assert "payload ->> 'user_id' <> btrim(payload ->> 'user_id')" in upgrade_sql
    assert "fallback_value" not in upgrade_sql
    assert "using enqueue time" not in upgrade_sql.lower()
    assert "ON persistence_outbox (handler, usage_tenant_name, usage_event_key)" in upgrade_sql
