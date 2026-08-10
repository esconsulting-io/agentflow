"""Pin the provider-neutral LLM key-source migration."""

from __future__ import annotations

import importlib
from typing import Any

import pytest

from framework.database.migration_models import LLMConfigurationModel

pytestmark = pytest.mark.unit


def _load_migration_module():
    return importlib.reload(importlib.import_module("migrations.versions.0178_neutralize_llm_key_source"))


class _FakeOp:
    def __init__(self) -> None:
        self.calls: list[tuple[str, Any]] = []

    def drop_constraint(self, name: str, table: str, *, type_: str) -> None:
        self.calls.append(("drop_constraint", (name, table, type_)))

    def execute(self, statement: object) -> None:
        self.calls.append(("execute", statement))

    def alter_column(self, table: str, column: str, **kwargs: object) -> None:
        self.calls.append(("alter_column", (table, column, kwargs)))

    def create_check_constraint(self, name: str, table: str, condition: str) -> None:
        self.calls.append(("create_check_constraint", (name, table, condition)))


def _run(direction: str) -> list[tuple[str, Any]]:
    module = _load_migration_module()
    fake_op = _FakeOp()
    module.op = fake_op  # type: ignore[attr-defined]
    try:
        getattr(module, direction)()
    finally:
        module.op = importlib.import_module("alembic").op  # type: ignore[attr-defined]
    return fake_op.calls


def test_neutralize_llm_key_source_revision_chain_and_model_default() -> None:
    module = _load_migration_module()

    assert module.revision == "0178_neutralize_llm_key_source"
    assert module.down_revision == "0177_custom_api_integrations"
    assert str(LLMConfigurationModel.__table__.columns["key_source"].server_default.arg) == "platform"


@pytest.mark.parametrize(
    ("direction", "old", "new"),
    (("upgrade", "syncly", "platform"), ("downgrade", "platform", "syncly")),
)
def test_migration_replaces_rows_default_and_constraint(direction: str, old: str, new: str) -> None:
    calls = _run(direction)

    assert [name for name, _ in calls] == [
        "drop_constraint",
        "execute",
        "alter_column",
        "create_check_constraint",
    ]
    assert calls[0][1] == ("check_llm_key_source", "llm_configurations", "check")

    statement = calls[1][1]
    assert str(statement) == "UPDATE llm_configurations SET key_source = :new WHERE key_source = :old"
    assert statement._bindparams["old"].value == old
    assert statement._bindparams["new"].value == new

    table, column, kwargs = calls[2][1]
    assert (table, column) == ("llm_configurations", "key_source")
    assert kwargs["existing_nullable"] is False
    assert kwargs["server_default"] == new
    assert calls[3][1] == (
        "check_llm_key_source",
        "llm_configurations",
        f"key_source IN ('{new}', 'tenant')",
    )
