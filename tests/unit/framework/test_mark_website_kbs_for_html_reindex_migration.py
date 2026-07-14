"""Pin the tenant-safe website HTML reindex migration."""

from __future__ import annotations

import importlib
from typing import Any

import pytest

pytestmark = pytest.mark.unit


def _load_migration_module():
    return importlib.reload(importlib.import_module("migrations.versions.0129_mark_website_kbs_for_html_reindex"))


def test_website_reindex_migration_marks_only_website_rows() -> None:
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

    assert module.revision == "0129_mark_website_kbs_for_html_reindex"
    assert module.down_revision == "0128_canonical_ui_icon_keys"
    assert len(statements) == 1
    sql = str(statements[0])
    assert "UPDATE knowledge_bases" in sql
    assert "config->>'source_type' = 'website'" in sql
    assert "{needs_reindex}" in sql
    assert "{needs_refresh}" in sql
    assert "jsonb_typeof(config->'source_config') = 'object'" in sql
