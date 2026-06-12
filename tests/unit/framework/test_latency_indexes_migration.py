from __future__ import annotations

import importlib
from typing import Any

import pytest

pytestmark = pytest.mark.unit


def test_latency_indexes_downgrade_drops_both_indexes_for_rollback() -> None:
    module = importlib.reload(importlib.import_module("migrations.versions.0096_latency_indexes"))
    dropped_indexes: list[tuple[str, str]] = []

    class _FakeOp:
        def create_index(self, name: str, table_name: str, columns: list[Any], **kwargs: Any) -> None:
            raise AssertionError(f"upgrade should not run in this test: {name} on {table_name}")

        def drop_index(self, name: str, *, table_name: str) -> None:
            dropped_indexes.append((name, table_name))

    module.op = _FakeOp()  # type: ignore[attr-defined]

    try:
        module.downgrade()
    finally:
        module.op = importlib.import_module("alembic").op  # type: ignore[attr-defined]

    assert dropped_indexes == [
        ("idx_conversations_active_updated_at", "conversations"),
        ("idx_cp_visible_messages", "conversation_parts"),
    ]


def test_visible_messages_index_predicate_matches_runtime_truthy_flags() -> None:
    module = importlib.reload(importlib.import_module("migrations.versions.0096_latency_indexes"))
    created_indexes: list[dict[str, Any]] = []

    class _FakeOp:
        def create_index(
            self,
            name: str,
            table_name: str,
            columns: list[Any],
            **kwargs: Any,
        ) -> None:
            created_indexes.append(
                {
                    "name": name,
                    "table_name": table_name,
                    "columns": columns,
                    "where": kwargs.get("postgresql_where"),
                }
            )

        def drop_index(self, name: str, *, table_name: str) -> None:
            raise AssertionError(f"downgrade should not run in this test: {name} on {table_name}")

    module.op = _FakeOp()  # type: ignore[attr-defined]

    try:
        module.upgrade()
    finally:
        module.op = importlib.import_module("alembic").op  # type: ignore[attr-defined]

    visible_index = next(index for index in created_indexes if index["name"] == "idx_cp_visible_messages")
    predicate = str(visible_index["where"])

    for flag in ("ui_hidden", "hidden", "injected"):
        assert f"LOWER(TRIM(extra_metadata->>'{flag}')) IN ('true', '1', 'yes')" in predicate
        assert f"COALESCE(LOWER(TRIM(extra_metadata->>'{flag}'))" in predicate
    assert "<> 'true'" not in predicate
    assert "::boolean" not in predicate
