from __future__ import annotations

import importlib

import pytest

from framework.guardrails.definition import guardrail_id_for

pytestmark = [pytest.mark.unit, pytest.mark.fast]


class _FakeBind:
    def __init__(self) -> None:
        self.executions: list[tuple[str, dict[str, object]]] = []

    def execute(self, statement: object, params: dict[str, object]) -> None:
        self.executions.append((str(statement), params))


def _run_migration(direction: str) -> list[tuple[str, dict[str, object]]]:
    migration = importlib.reload(importlib.import_module("migrations.versions.0159_prompt_injection_guardrail"))
    bind = _FakeBind()

    class _FakeOp:
        @staticmethod
        def get_bind() -> _FakeBind:
            return bind

    original_op = migration.op
    migration.op = _FakeOp()  # type: ignore[assignment]
    try:
        getattr(migration, direction)()
    finally:
        migration.op = original_op

    return bind.executions


def test_upgrade_catalogs_prompt_injection_without_assigning_it() -> None:
    [(statement, params)] = _run_migration("upgrade")

    assert params["id"] == guardrail_id_for("prompt_injection_detection")
    assert params["slug"] == "prompt_injection_detection"
    assert "'prompt', 'blocking', 'deterministic'" in statement
    assert "true, true, false" in statement
    assert "ON CONFLICT (id) DO NOTHING" in statement
    assert "INSERT INTO agent_guardrails" not in statement


def test_downgrade_removes_only_the_prompt_injection_catalog_entry() -> None:
    assignment, catalog = _run_migration("downgrade")

    assert "DELETE FROM agent_guardrails" in assignment[0]
    assert assignment[1] == {"id": guardrail_id_for("prompt_injection_detection")}
    assert "DELETE FROM guardrails" in catalog[0]
    assert "slug = :slug" in catalog[0]
    assert catalog[1] == {
        "id": guardrail_id_for("prompt_injection_detection"),
        "slug": "prompt_injection_detection",
    }
