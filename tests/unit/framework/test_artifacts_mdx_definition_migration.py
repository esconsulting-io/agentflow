"""Prove the A2MDX migration is additive and preserves legacy renderers."""

from __future__ import annotations

import importlib
from typing import Any

import pytest

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def _migration():
    return importlib.reload(importlib.import_module("migrations.versions.0154_artifacts_mdx_definition"))


class _FakeOp:
    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple[Any, ...]]] = []

    def add_column(self, *args: Any) -> None:
        self.calls.append(("add_column", args))

    def create_check_constraint(self, *args: Any) -> None:
        self.calls.append(("create_check_constraint", args))

    def drop_constraint(self, *args: Any, **kwargs: Any) -> None:
        self.calls.append(("drop_constraint", (*args, kwargs)))

    def drop_column(self, *args: Any) -> None:
        self.calls.append(("drop_column", args))


def _run(direction: str) -> list[tuple[str, tuple[Any, ...]]]:
    migration = _migration()
    fake = _FakeOp()
    original = migration.op
    migration.op = fake
    try:
        getattr(migration, direction)()
    finally:
        migration.op = original
    return fake.calls


def test_revision_extends_current_main_chain() -> None:
    migration = _migration()

    assert migration.revision == "0154_artifacts_mdx_definition"
    assert migration.down_revision == "0153_memory_source_and_valid_until"


def test_upgrade_only_adds_a2mdx_contract() -> None:
    calls = _run("upgrade")

    assert [name for name, _args in calls] == [
        "add_column",
        "add_column",
        "create_check_constraint",
        "create_check_constraint",
        "create_check_constraint",
    ]
    assert [args[1].name for name, args in calls if name == "add_column"] == ["mdx_source", "example_data"]
    assert all(name != "drop_column" for name, _args in calls)


def test_downgrade_removes_only_a2mdx_columns() -> None:
    calls = _run("downgrade")

    dropped_columns = [args[1] for name, args in calls if name == "drop_column"]
    assert dropped_columns == ["example_data", "mdx_source"]
    assert "render_spec" not in dropped_columns
    assert "example_content" not in dropped_columns
