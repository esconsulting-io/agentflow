"""Pin the canonical UI icon key migration."""

from __future__ import annotations

import importlib
import json
from typing import Any

import pytest

from framework.knowledge.icon_contract import KB_UI_ICON_KEYS

pytestmark = pytest.mark.unit


def _load_migration_module():
    return importlib.reload(importlib.import_module("migrations.versions.0128_canonical_ui_icon_keys"))


def test_canonical_ui_icon_key_migration_updates_every_persisted_icon_surface() -> None:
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

    assert module.revision == "0128_canonical_ui_icon_keys"
    assert module.down_revision == "0127_merge_agent_tool_and_skill_heads"
    assert len(statements) == 8

    joined_sql = "\n".join(str(statement) for statement in statements)
    for table in (
        "agents",
        "artifacts",
        "mention_types",
        "mcp_servers",
        "knowledge_bases",
        "tools",
        "conversation_parts",
        "batch_jobs",
    ):
        assert f"UPDATE {table} AS target" in joined_sql
    assert "{config,display_icon}" in joined_sql

    mappings = [
        json.loads(statement._bindparams["icon_renames"].value)  # type: ignore[attr-defined]
        for statement in statements
    ]
    assert all(mapping == module._ICON_RENAMES for mapping in mappings)


def test_every_knowledge_base_migration_target_is_in_the_kb_write_contract() -> None:
    module = _load_migration_module()

    assert set(module._ICON_RENAMES.values()) <= KB_UI_ICON_KEYS
