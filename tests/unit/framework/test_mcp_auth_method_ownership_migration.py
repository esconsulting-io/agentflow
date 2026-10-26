"""Pin the MCP auth-method ownership migration contract."""

from __future__ import annotations

import importlib
from typing import Any

from sqlalchemy import CheckConstraint

from framework.database.migration_models import McpOauthState, McpServer


def test_mcp_auth_method_ownership_revision_chain() -> None:
    module = importlib.import_module("migrations.versions.0188_mcp_auth_method_ownership")

    assert module.revision == "0188_mcp_auth_method_ownership"
    assert module.down_revision == "0187_retire_atscale_demo_artifact"


def test_mcp_auth_method_ownership_upgrade_contract() -> None:
    module = importlib.reload(importlib.import_module("migrations.versions.0188_mcp_auth_method_ownership"))
    actions: list[tuple[str, Any]] = []

    class _FakeOp:
        def add_column(self, table: str, column: Any) -> None:
            actions.append(("add_column", (table, column)))

        def execute(self, statement: Any) -> None:
            actions.append(("execute", str(statement)))

        def create_check_constraint(self, name: str, table: str, condition: str) -> None:
            actions.append(("create_check_constraint", (name, table, condition)))

        def alter_column(self, table: str, column: str, **kwargs: Any) -> None:
            actions.append(("alter_column", (table, column, kwargs)))

    module.op = _FakeOp()  # type: ignore[assignment]
    try:
        module.upgrade()
    finally:
        module.op = importlib.import_module("alembic").op  # type: ignore[assignment]

    sql = " ".join(payload for action, payload in actions if action == "execute")
    assert "WHEN auth_type = 'oauth' THEN ARRAY['user']" in sql
    assert "ELSE ARRAY['tenant']" in sql
    assert "credential.auth_type <> server.auth_type" in sql
    assert "server.auth_type = 'none'" in sql
    assert "server.oauth_client_id IS NOT NULL" in sql
    assert "SET background_safe = false" in sql
    assert sql.index("credential.auth_type = 'static_headers'") < sql.index("server.allowed_credential_scopes")
    added = {(payload[0], payload[1].name) for action, payload in actions if action == "add_column"}
    assert added == {
        ("mcp_servers", "auth_type"),
        ("mcp_oauth_states", "flow_status"),
        ("mcp_oauth_states", "failure_reason"),
    }


def test_mcp_models_match_auth_method_ownership_contract() -> None:
    server_constraints = {
        constraint.name: str(constraint.sqltext)
        for constraint in McpServer.__table__.constraints
        if isinstance(constraint, CheckConstraint)
    }
    state_constraints = {
        constraint.name: str(constraint.sqltext)
        for constraint in McpOauthState.__table__.constraints
        if isinstance(constraint, CheckConstraint)
    }

    assert McpServer.__table__.c.auth_type.nullable is False
    assert "auth_type = 'oauth'" in server_constraints["check_mcp_servers_auth_scope_ownership"]
    assert McpOauthState.__table__.c.state.type.length == 255
    assert McpOauthState.__table__.c.flow_status.nullable is False
    assert "completed" in state_constraints["check_mcp_oauth_states_flow_status"]
