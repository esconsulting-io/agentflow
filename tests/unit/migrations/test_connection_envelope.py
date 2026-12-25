"""Every Alembic lineage, core or extension, runs inside one connection envelope (MIG-4, CQ-092)."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from agentflow_core.extensions.public_ddl_guard import diff_public_schema
from agentflow_core.migrations import connection_envelope
from agentflow_core.migrations.connection_envelope import migration_connection_options, migration_context_options

_REPO = Path(__file__).resolve().parents[3]
# Every Alembic environment in the repository. A new env.py must join this list and use the envelope.
_ENVIRONMENTS = ("agentflow_core/migrations/env.py", "agentflow_core/extensions/alembic/env.py")


def _calls(tree: ast.AST) -> list[ast.Call]:
    return [node for node in ast.walk(tree) if isinstance(node, ast.Call)]


def _name(call: ast.Call) -> str:
    func = call.func
    return func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")


def test_the_environment_list_is_complete():
    found = {
        path.relative_to(_REPO).as_posix()
        for root in ("agentflow_core/migrations", "agentflow_core")
        for path in (_REPO / root).rglob("env.py")
    }
    assert found == set(_ENVIRONMENTS)


@pytest.mark.parametrize("relative_path", _ENVIRONMENTS)
def test_every_environment_uses_the_shared_envelope(relative_path: str):
    tree = ast.parse((_REPO / relative_path).read_text(encoding="utf-8"))
    calls = _calls(tree)
    names = {_name(call) for call in calls}
    assert "create_engine" not in names, "build the engine with migrations.connection_envelope.create_migration_engine"
    assert "create_migration_engine" in names
    configures = [call for call in calls if _name(call) == "configure"]
    assert configures
    for call in configures:
        spreads = [kw.value for kw in call.keywords if kw.arg is None]
        explicit = {kw.arg for kw in call.keywords}
        assert "transaction_per_migration" not in explicit
        assert any(
            isinstance(value, ast.Call) and _name(value) == "migration_context_options" for value in spreads
        ) or any(isinstance(value, ast.Name) and value.id == "options" for value in spreads), (
            f"{relative_path}:{call.lineno} context.configure must spread **migration_context_options()"
        )


def test_extension_environment_installs_the_public_ddl_guard():
    tree = ast.parse((_REPO / "agentflow_core/extensions/alembic/env.py").read_text(encoding="utf-8"))
    configure = next(call for call in _calls(tree) if _name(call) == "configure")
    assert "on_version_apply" in {kw.arg for kw in configure.keywords}
    assert "snapshot_public_schema" in {_name(call) for call in _calls(tree)}


def test_context_options_commit_each_revision_alone():
    assert migration_context_options() == {"transaction_per_migration": True}


def test_connection_options_carry_the_operator_timeouts(monkeypatch):
    monkeypatch.setattr(connection_envelope, "migration_timeouts", lambda: (7, 900))
    options = migration_connection_options("postgresql://u@h/db?options=-c%20application_name%3Dx")
    assert options == "-c application_name=x -c timezone=UTC -c lock_timeout=7s -c statement_timeout=900s"


def test_connection_options_bind_the_extension_search_path(monkeypatch):
    monkeypatch.setattr(connection_envelope, "migration_timeouts", lambda: (5, 0))
    options = migration_connection_options("postgresql://u@h/db", search_path=("agentflow_ext_ab12", "public"))
    assert options.endswith("-c statement_timeout=0s -c search_path=agentflow_ext_ab12,public")


@pytest.mark.parametrize("entry", ["Public", "a b", "x;drop", ""])
def test_connection_options_reject_unsafe_search_path_entries(monkeypatch, entry: str):
    monkeypatch.setattr(connection_envelope, "migration_timeouts", lambda: (5, 0))
    with pytest.raises(ValueError, match="plain lowercase identifiers"):
        migration_connection_options("postgresql://u@h/db", search_path=(entry,))


def test_public_schema_diff_reports_added_and_removed_objects():
    before = frozenset({("relation", "agents", "r"), ("column", "agents.id", "uuid NOT NULL")})
    after = frozenset({("relation", "agents", "r"), ("column", "agents.id", "text NOT NULL")})
    diff = diff_public_schema(before, after)
    assert diff
    assert diff.describe() == "+ column agents.id: text NOT NULL\n- column agents.id: uuid NOT NULL"
    assert not diff_public_schema(before, before)
