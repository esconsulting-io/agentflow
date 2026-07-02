"""Pin the Chat Latest to GPT-5.5 migration."""

from __future__ import annotations

import importlib
from typing import Any

import pytest

pytestmark = pytest.mark.unit


def _load_migration_module():
    return importlib.reload(importlib.import_module("migrations.versions.0113_migrate_chat_latest_to_gpt55"))


def test_chat_latest_model_migration_revision_chain() -> None:
    module = _load_migration_module()

    assert module.revision == "0113_migrate_chat_latest_to_gpt55"
    assert module.down_revision == "0112_llm_request_snapshots"


def test_chat_latest_model_migration_updates_saved_selections_and_prunes_policy_lists() -> None:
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

    assert len(statements) == 6
    joined_sql = "\n".join(str(statement) for statement in statements)
    assert "UPDATE agents" in joined_sql
    assert joined_sql.count("UPDATE user_settings") == 3
    assert "UPDATE tenant_config" in joined_sql
    assert "UPDATE llm_configurations" in joined_sql
    assert "jsonb_array_elements(llm_disabled_models)" in joined_sql
    assert "jsonb_array_elements(allowed_models)" in joined_sql
    assert joined_sql.count("WITH ORDINALITY") == 2
    assert joined_sql.count("ORDER BY item.ordinality") == 2
    assert "item.value <> to_jsonb(CAST(:invalid_model AS text))" in joined_sql

    for path in ("selectedModel", "backgroundModel", "subAgentModel"):
        assert f"{{model,{path}}}" in joined_sql

    for statement in statements:
        bind_values = {name: bind.value for name, bind in statement._bindparams.items()}
        assert bind_values["invalid_model"] == "openai/chat-latest"
        replacement_value = bind_values.get("replacement_model", bind_values.get("replacement"))
        if replacement_value is not None:
            assert replacement_value in {"openai/gpt-5.5", '"openai/gpt-5.5"'}


def test_chat_latest_model_migration_downgrade_is_noop() -> None:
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
