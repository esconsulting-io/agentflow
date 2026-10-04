from __future__ import annotations

from importlib import import_module
from typing import Any

import pytest
from sqlalchemy import CheckConstraint

from framework.database.migration_models import KBCreationResourceLedgerModel

pytestmark = [pytest.mark.unit, pytest.mark.fast]


class _ScalarResult:
    def scalar_one(self) -> bool:
        return True


class _DowngradeOp:
    def __init__(self) -> None:
        self.statements: list[str] = []
        self.destructive_calls: list[str] = []

    def get_bind(self) -> _DowngradeOp:
        return self

    def execute(self, statement: object, *_args: Any, **_kwargs: Any) -> _ScalarResult | None:
        rendered = str(statement)
        self.statements.append(rendered)
        if "SELECT EXISTS" in rendered:
            return _ScalarResult()
        return None

    def drop_constraint(self, *_args: Any, **_kwargs: Any) -> None:
        self.destructive_calls.append("drop_constraint")

    def drop_column(self, *_args: Any, **_kwargs: Any) -> None:
        self.destructive_calls.append("drop_column")


def test_upload_custody_migration_extends_current_tenant_head() -> None:
    migration = import_module("migrations.versions.0248_kb_upload_custody_lease")

    assert migration.revision == "0248_kb_upload_custody_lease"
    assert migration.down_revision == "0247_merge_kb_topic_heads"


def test_creation_resource_ledger_models_upload_lease_custody() -> None:
    columns = KBCreationResourceLedgerModel.__table__.columns

    assert columns["upload_lease_token"].nullable
    assert columns["upload_lease_token"].type.length == 64
    assert columns["upload_lease_expires_at"].nullable

    status_constraint = next(
        constraint
        for constraint in KBCreationResourceLedgerModel.__table__.constraints
        if isinstance(constraint, CheckConstraint) and constraint.name == "ck_kb_creation_resource_status"
    )
    assert "'uploading'" in str(status_constraint.sqltext)


def test_upload_custody_downgrade_refuses_data_loss_before_writes(monkeypatch: pytest.MonkeyPatch) -> None:
    migration = import_module("migrations.versions.0248_kb_upload_custody_lease")
    fake_op = _DowngradeOp()
    monkeypatch.setattr(migration, "op", fake_op)
    monkeypatch.delenv("ALLOW_DESTRUCTIVE_KB_UPLOAD_CUSTODY_DOWNGRADE", raising=False)

    with pytest.raises(RuntimeError, match="refusing to discard active knowledge-base upload custody"):
        migration.downgrade()

    assert not any(statement.lstrip().startswith(("UPDATE", "ALTER")) for statement in fake_op.statements)
    assert fake_op.destructive_calls == []
