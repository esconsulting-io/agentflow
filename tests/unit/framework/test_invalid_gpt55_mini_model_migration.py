"""Pin cleanup for the retired GPT-5.5 mini model ID."""

from __future__ import annotations

import importlib
from typing import Any

import pytest

pytestmark = pytest.mark.unit


def _load_migration_module():
    return importlib.reload(importlib.import_module("migrations.versions.0078_backfill_invalid_gpt55_mini_models"))


def test_invalid_gpt55_mini_migration_revision_chain() -> None:
    module = _load_migration_module()

    assert module.revision == "0078_backfill_invalid_gpt55_mini_models"
    assert module.down_revision == "0077_conversation_schema_cleanup"


def test_invalid_gpt55_mini_migration_updates_agents_and_user_settings() -> None:
    module = _load_migration_module()
    statements: list[Any] = []

    class _FakeOp:
        def execute(self, statement: object) -> None:
            statements.append(statement)

    module.op = _FakeOp()  # type: ignore[attr-defined]

    try:
        module.upgrade()
    finally:
        module.op = importlib.import_module("alembic").op  # type: ignore[attr-defined]

    assert len(statements) == 4
    agent_sql = str(statements[0])
    assert "UPDATE agents" in agent_sql
    assert "llm_config = jsonb_set(" in agent_sql
    assert "llm_config->>'model' = :invalid_model" in agent_sql
    assert "updated_at = now()" in agent_sql

    user_setting_sql = "\n".join(str(statement) for statement in statements[1:])
    assert user_setting_sql.count("UPDATE user_settings") == 3
    for path in ("selectedModel", "backgroundModel", "subAgentModel"):
        assert f"{{model,{path}}}" in user_setting_sql

    for statement in statements:
        bind_values = {name: bind.value for name, bind in statement._bindparams.items()}
        assert bind_values["invalid_model"] == "openai/gpt-5.5-mini"
        replacement_value = bind_values.get("replacement_model", bind_values.get("replacement"))
        assert replacement_value in {"openai/gpt-5.4-mini", '"openai/gpt-5.4-mini"'}


def test_invalid_gpt55_mini_migration_downgrade_is_noop() -> None:
    module = _load_migration_module()
    statements: list[object] = []

    class _FakeOp:
        def execute(self, statement: object) -> None:
            statements.append(statement)

    module.op = _FakeOp()  # type: ignore[attr-defined]

    try:
        module.downgrade()
    finally:
        module.op = importlib.import_module("alembic").op  # type: ignore[attr-defined]

    assert statements == []
