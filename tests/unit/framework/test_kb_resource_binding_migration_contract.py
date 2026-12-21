"""Contract tests for knowledge-base resource-binding canonicalization."""

from importlib import import_module
from unittest.mock import Mock, call


def test_binding_migration_fails_closed_before_canonical_update(monkeypatch) -> None:
    migration = import_module("agentflow_core.migrations.versions.0249_canonicalize_kb_resource_bindings")
    execute = Mock()
    monkeypatch.setattr(migration.op, "execute", execute)

    migration.upgrade()

    statements = [str(item.args[0]) for item in execute.call_args_list]
    assert migration.down_revision == "0248_kb_upload_custody_lease"
    assert "legacy_kb.owner_provider = binding.provider" in migration._RESOLVED_KB_ID
    assert "legacy_kb.owner_scope_type = binding.scope_type" in migration._RESOLVED_KB_ID
    assert "legacy_kb.owner_scope_id = binding.scope_id" in migration._RESOLVED_KB_ID
    assert len(statements) == 7
    assert "ambiguous name in its owner scope" in statements[0]
    assert "unresolved knowledge-base deny binding" in statements[1]
    assert "UPDATE runtime_session_snapshots" in statements[2]
    assert "DELETE FROM scoped_resource_bindings" in statements[3]
    assert "binding.binding_action = 'add'" in statements[3]
    assert "count(DISTINCT" in statements[4]
    assert "row_number() OVER" in statements[5]
    assert "SET resource_type = 'knowledge_base'" in statements[6]
    assert execute.call_args_list == [call(statement) for statement in statements]
