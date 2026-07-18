from __future__ import annotations

import importlib
from types import SimpleNamespace

import pytest


def _migration():
    return importlib.reload(importlib.import_module("migrations.versions.0144_constrain_mention_triggers"))


class _ScalarResult:
    def __init__(self, values: list[str]):
        self._values = values

    def scalars(self):
        return self

    def all(self) -> list[str]:
        return self._values


def test_trigger_constraint_migration_extends_current_head():
    migration = _migration()

    assert migration.revision == "0144_constrain_mention_triggers"
    assert migration.down_revision == "0143_drop_skill_required_any_tools"


def test_trigger_constraint_migration_audits_before_creating_constraint(monkeypatch):
    migration = _migration()
    calls: list[tuple[str, object]] = []
    connection = SimpleNamespace(execute=lambda statement: (calls.append(("execute", statement)), _ScalarResult([]))[1])
    fake_op = SimpleNamespace(
        get_bind=lambda: connection,
        create_check_constraint=lambda *args, **kwargs: calls.append(("create", (args, kwargs))),
    )
    monkeypatch.setattr(migration, "op", fake_op)

    migration.upgrade()

    assert [kind for kind, _value in calls] == ["execute", "create"]
    assert calls[1][1] == (
        ("check_mention_types_trigger_allowed", "mention_types", "trigger IN ('@', '#', '/')"),
        {},
    )


def test_trigger_constraint_migration_fails_loudly_without_rewriting(monkeypatch):
    migration = _migration()
    calls: list[str] = []
    connection = SimpleNamespace(execute=lambda _statement: _ScalarResult(["!", "@@"]))
    fake_op = SimpleNamespace(
        get_bind=lambda: connection,
        create_check_constraint=lambda *_args, **_kwargs: calls.append("create"),
    )
    monkeypatch.setattr(migration, "op", fake_op)

    with pytest.raises(RuntimeError, match=r"unsupported persisted mention triggers: '!', '@@'"):
        migration.upgrade()

    assert calls == []


def test_trigger_constraint_migration_downgrade_drops_only_constraint(monkeypatch):
    migration = _migration()
    calls: list[tuple[tuple[object, ...], dict[str, object]]] = []
    monkeypatch.setattr(
        migration,
        "op",
        SimpleNamespace(drop_constraint=lambda *args, **kwargs: calls.append((args, kwargs))),
    )

    migration.downgrade()

    assert calls == [(("check_mention_types_trigger_allowed", "mention_types"), {"type_": "check"})]
