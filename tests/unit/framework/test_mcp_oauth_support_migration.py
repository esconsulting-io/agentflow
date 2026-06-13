"""Pin the schema changes in migration 0098 (MCP OAuth foundation)."""

from __future__ import annotations

import importlib

import pytest

pytestmark = pytest.mark.unit


class _FakeOp:
    def __init__(self) -> None:
        self.calls: list[str] = []

    def drop_constraint(self, name: str, table: str, *, type_: str | None = None) -> None:
        self.calls.append(f"drop_constraint:{table}.{name}")

    def create_check_constraint(self, name: str, table: str, condition: str) -> None:
        self.calls.append(f"create_check_constraint:{table}.{name}:{condition}")

    def add_column(self, table: str, column) -> None:  # noqa: ANN001
        self.calls.append(f"add_column:{table}.{column.name}")

    def drop_column(self, table: str, column: str) -> None:
        self.calls.append(f"drop_column:{table}.{column}")

    def create_table(self, name: str, *args, **kwargs) -> None:  # noqa: ANN002, ANN003
        self.calls.append(f"create_table:{name}")

    def drop_table(self, name: str) -> None:
        self.calls.append(f"drop_table:{name}")

    def create_index(self, name: str, table: str, columns) -> None:  # noqa: ANN001
        self.calls.append(f"create_index:{name}")

    def drop_index(self, name: str, *, table_name: str | None = None) -> None:
        self.calls.append(f"drop_index:{name}")


def _load_migration_module():
    return importlib.reload(importlib.import_module("migrations.versions.0098_mcp_oauth_support"))


def test_mcp_oauth_support_migration_revision_chain() -> None:
    module = _load_migration_module()

    assert module.revision == "0098_mcp_oauth_support"
    assert module.down_revision == "0097_admin_audit_skill_revisions"


def _run(direction: str) -> list[str]:
    module = _load_migration_module()
    fake_op = _FakeOp()
    try:
        module.op = fake_op
        getattr(module, direction)()
    finally:
        module.op = importlib.import_module("alembic").op
    return fake_op.calls


def test_upgrade_broadens_auth_type_and_status_and_adds_oauth_schema() -> None:
    calls = _run("upgrade")
    joined = "\n".join(calls)

    assert "auth_type IN ('none', 'static_headers', 'oauth')" in joined
    assert "status IN ('active', 'disabled', 'needs_reauth')" in joined
    assert "add_column:mcp_credentials.token_expires_at" in calls
    assert "add_column:mcp_servers.oauth_issuer" in calls
    assert "add_column:mcp_servers.oauth_client_id" in calls
    assert "add_column:mcp_servers.oauth_client_secret_encrypted" in calls
    assert "add_column:mcp_servers.oauth_scopes" in calls
    assert "create_table:mcp_oauth_states" in calls
    assert "create_index:idx_mcp_oauth_states_expires_at" in calls


def test_downgrade_restores_original_auth_type_and_status_and_drops_oauth_schema() -> None:
    calls = _run("downgrade")
    joined = "\n".join(calls)

    assert "drop_index:idx_mcp_oauth_states_expires_at" in calls
    assert "drop_table:mcp_oauth_states" in calls
    assert "drop_column:mcp_servers.oauth_scopes" in calls
    assert "drop_column:mcp_servers.oauth_client_secret_encrypted" in calls
    assert "drop_column:mcp_servers.oauth_client_id" in calls
    assert "drop_column:mcp_servers.oauth_issuer" in calls
    assert "drop_column:mcp_credentials.token_expires_at" in calls
    assert "auth_type IN ('none', 'static_headers')" in joined
    assert "status IN ('active', 'disabled')" in joined
