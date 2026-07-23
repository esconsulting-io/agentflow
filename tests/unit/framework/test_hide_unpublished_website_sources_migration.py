"""Pin the source-aware publication cleanup migration."""

from __future__ import annotations

import importlib
from typing import Any

import pytest

pytestmark = pytest.mark.unit


def test_migration_hides_only_unpublished_website_sources() -> None:
    module = importlib.reload(importlib.import_module("migrations.versions.0154_hide_unpublished_website_sources"))
    statements: list[Any] = []

    class _FakeOp:
        def execute(self, statement: object) -> None:
            statements.append(statement)

    module.op = _FakeOp()  # type: ignore[attr-defined]
    try:
        module.upgrade()
    finally:
        module.op = importlib.import_module("alembic").op  # type: ignore[attr-defined]

    assert module.revision == "0154_hide_unpublished_website_sources"
    assert module.down_revision == "0153_memory_source_and_valid_until"
    assert len(statements) == 1
    sql = str(statements[0])
    assert "is_active = false" in sql
    assert "jsonb_set" in sql
    assert "processing_status" in sql
    assert "cleanup_pending" in sql
    assert "config->>'source_type' = 'website'" in sql
    assert "NOT EXISTS" in sql
    assert "FROM kb_documents" in sql
    assert "document.kb_id = kb.id" in sql
