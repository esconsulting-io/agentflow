"""Pin the LLM provider constraint migration for OpenRouter."""

from __future__ import annotations

import importlib

import pytest

pytestmark = pytest.mark.unit


def _load_migration_module():
    return importlib.reload(importlib.import_module("migrations.versions.0107_openrouter_llm_provider_constraint"))


class _FakeResult:
    def __init__(self, value: bool) -> None:
        self._value = value

    def scalar(self) -> bool:
        return self._value


class _FakeBind:
    def __init__(self, rows_exist: bool, calls: list[str]) -> None:
        self._rows_exist = rows_exist
        self._calls = calls

    def execute(self, statement: object) -> _FakeResult:
        self._calls.append(f"bind_execute:{statement}")
        return _FakeResult(self._rows_exist)


class _FakeOp:
    def __init__(self, *, rows_exist: bool = False) -> None:
        self.calls: list[str] = []
        self._bind = _FakeBind(rows_exist, self.calls)

    def get_bind(self) -> _FakeBind:
        return self._bind

    def execute(self, statement: str) -> None:
        self.calls.append(f"execute:{statement}")

    def create_check_constraint(self, name: str, table: str, condition: str) -> None:
        self.calls.append(f"create_check_constraint:{name}:{table}:{condition}")


def test_openrouter_llm_provider_migration_revision_chain() -> None:
    module = _load_migration_module()

    assert module.revision == "0107_openrouter_llm_provider_constraint"
    assert module.down_revision == "0106_trace_phase_part_types"


def test_upgrade_allows_bedrock_and_openrouter_provider_rows() -> None:
    module = _load_migration_module()
    fake_op = _FakeOp()
    module.op = fake_op  # type: ignore[attr-defined]

    try:
        module.upgrade()
    finally:
        module.op = importlib.import_module("alembic").op  # type: ignore[attr-defined]

    joined = "\n".join(fake_op.calls)
    assert "DROP CONSTRAINT IF EXISTS check_llm_provider" in joined
    assert "provider IN ('openai', 'anthropic', 'google', 'xai', 'bedrock', 'openrouter')" in joined


def test_downgrade_rejects_provider_rows_outside_old_allowlist() -> None:
    module = _load_migration_module()
    fake_op = _FakeOp(rows_exist=True)
    module.op = fake_op  # type: ignore[attr-defined]

    try:
        with pytest.raises(RuntimeError, match="outside the old openai/anthropic/google/xai allowlist"):
            module.downgrade()
    finally:
        module.op = importlib.import_module("alembic").op  # type: ignore[attr-defined]

    assert "provider NOT IN ('openai', 'anthropic', 'google', 'xai')" in "\n".join(fake_op.calls)
    assert not any(call.startswith("execute:ALTER TABLE llm_configurations DROP CONSTRAINT") for call in fake_op.calls)
    assert not any(call.startswith("create_check_constraint") for call in fake_op.calls)


def test_downgrade_restores_old_constraint_when_safe() -> None:
    module = _load_migration_module()
    fake_op = _FakeOp(rows_exist=False)
    module.op = fake_op  # type: ignore[attr-defined]

    try:
        module.downgrade()
    finally:
        module.op = importlib.import_module("alembic").op  # type: ignore[attr-defined]

    joined = "\n".join(fake_op.calls)
    assert "DROP CONSTRAINT IF EXISTS check_llm_provider" in joined
    assert "provider IN ('openai', 'anthropic', 'google', 'xai')" in joined
