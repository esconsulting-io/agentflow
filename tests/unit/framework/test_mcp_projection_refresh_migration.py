from __future__ import annotations

import importlib
from typing import Any


def test_mcp_projection_refresh_revision_chain() -> None:
    module = importlib.import_module("agentflow_core.migrations.versions.0191_mcp_projection_refresh")

    assert module.revision == "0191_mcp_projection_refresh"
    assert module.down_revision == "0189_mcp_user_tool_access"


def test_mcp_projection_refresh_adds_a_dedicated_credential_timestamp() -> None:
    module = importlib.reload(importlib.import_module("agentflow_core.migrations.versions.0191_mcp_projection_refresh"))
    actions: list[tuple[str, Any]] = []

    class _FakeOp:
        def add_column(self, table: str, column: Any) -> None:
            actions.append(("add_column", (table, column)))

        def drop_column(self, table: str, column: str) -> None:
            actions.append(("drop_column", (table, column)))

        def create_index(self, name: str, table: str, columns: list[str], **kwargs: Any) -> None:
            actions.append(("create_index", (name, table, columns, kwargs)))

        def drop_index(self, name: str, **kwargs: Any) -> None:
            actions.append(("drop_index", (name, kwargs)))

    module.op = _FakeOp()  # type: ignore[assignment]
    try:
        module.upgrade()
        module.downgrade()
    finally:
        module.op = importlib.import_module("alembic").op  # type: ignore[assignment]

    added_table, added_column = next(payload for action, payload in actions if action == "add_column")
    assert added_table == "mcp_credentials"
    assert added_column.name == "tool_projection_refreshed_at"
    assert added_column.nullable is True
    created_index = next(payload for action, payload in actions if action == "create_index")
    assert created_index[:3] == (
        "idx_mcp_credentials_projection_refresh_due",
        "mcp_credentials",
        ["tool_projection_refreshed_at", "updated_at"],
    )
    assert "status = 'active'" in str(created_index[3]["postgresql_where"])
    assert (
        "drop_index",
        (
            "idx_mcp_credentials_projection_refresh_due",
            {"table_name": "mcp_credentials"},
        ),
    ) in actions
    assert ("drop_column", ("mcp_credentials", "tool_projection_refreshed_at")) in actions
