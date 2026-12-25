from pathlib import Path

import pytest

from agentflow_core.scripts.audit_kb_binding_canonicalization import _AUDIT_SQL, resolve_tenants_for_audit


def test_binding_preflight_reports_conflicts_before_migration() -> None:
    assert (
        "default_transaction_read_only"
        in Path("agentflow_core/scripts/audit_kb_binding_canonicalization.py").read_text()
    )
    assert "policy_variant_count > 1" in _AUDIT_SQL
    assert "mergeable_duplicate_count" in _AUDIT_SQL
    assert "orphan_bindings" in _AUDIT_SQL
    assert "unresolved_deny" in _AUDIT_SQL
    assert "canonical_kb_id IS NULL" in _AUDIT_SQL
    assert "name_kb.owner_provider = binding.provider" in _AUDIT_SQL
    assert "name_kb.owner_scope_type = binding.scope_type" in _AUDIT_SQL
    assert "name_kb.owner_scope_id = binding.scope_id" in _AUDIT_SQL


def test_binding_preflight_requires_explicit_partial_coverage() -> None:
    with pytest.raises(ValueError, match="fleet audit"):
        resolve_tenants_for_audit(explicit_tenants=None, env={"TENANT_NAMES": "one,two"})

    assert resolve_tenants_for_audit(
        explicit_tenants=["one", "one", "two"],
        env={"TENANT_NAMES": "ignored"},
    ) == (["one", "two"], "explicit")
