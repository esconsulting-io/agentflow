from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from framework.plugins import ScopeRef, scoped_resource_strategy_registry
from framework.services.scoped_config_effective_service import compute_effective_resource_decisions
from framework.services.scoped_resource_binding_service import ScopedResourceBinding

pytestmark = [pytest.mark.unit, pytest.mark.fast]

_FIXTURE = Path("tests/fixtures/scoped_policy_scenarios.v1.json")
_EXPECTED_SHA256 = "a54e05935426c08faf33c48ec98d1473a3f871e0622492fec39cfd6d869ac88c"


def _binding(
    *,
    scope_type: str,
    scope_id: str,
    resource_type: str,
    resource_id: str,
    action: str,
) -> ScopedResourceBinding:
    return ScopedResourceBinding(
        id=f"{scope_id}-{action}",
        provider="fabrikam",
        scope_type=scope_type,
        scope_id=scope_id,
        resource_type=resource_type,
        resource_id=resource_id,
        binding_action=action,
        binding_document={},
        inheritance_policy="inherit",
        included_external_scope_ids=[],
        excluded_external_scope_ids=[],
        created_at=None,
        updated_at=None,
    )


def test_scoped_policy_scenario_fixture_has_stable_version_digest_and_registered_resources() -> None:
    raw = _FIXTURE.read_bytes()
    fixture = json.loads(raw)

    assert fixture["schemaVersion"] == 1
    assert fixture["pathOrder"] == ["product", "hq", "account"]
    assert hashlib.sha256(raw).hexdigest() == _EXPECTED_SHA256
    assert {(item["resource_type"], item["strategy"]) for item in fixture["resourceTypes"]} == {
        (item.resource_type, item.strategy) for item in scoped_resource_strategy_registry.list()
    }
    assert {scenario["id"] for scenario in fixture["scenarios"]} == {
        "hq-remove-child-inherits",
        "account-add-wins",
        "sibling-isolation",
        "reset-restores-hq",
    }


@pytest.mark.parametrize(
    ("resource_type", "strategy"),
    [
        (item["resource_type"], item["strategy"])
        for item in json.loads(_FIXTURE.read_text(encoding="utf-8"))["resourceTypes"]
    ],
)
def test_every_registered_resource_uses_product_hq_account_precedence(
    resource_type: str,
    strategy: str,
) -> None:
    resource_id = f"{resource_type}-fixture"
    product = _binding(
        scope_type="product",
        scope_id="product-mt",
        resource_type=resource_type,
        resource_id=resource_id,
        action="add",
    )
    hq_remove = _binding(
        scope_type="hq",
        scope_id="hq-cousteau",
        resource_type=resource_type,
        resource_id=resource_id,
        action="remove",
    )
    account_add = _binding(
        scope_type="account",
        scope_id="account-athens",
        resource_type=resource_type,
        resource_id=resource_id,
        action="add",
    )

    inherited = compute_effective_resource_decisions(
        [product, hq_remove],
        leaf_scope=ScopeRef(provider="fabrikam", scope_type="account", scope_id="account-athens"),
    )[0]
    overridden = compute_effective_resource_decisions(
        [product, hq_remove, account_add],
        leaf_scope=ScopeRef(provider="fabrikam", scope_type="account", scope_id="account-athens"),
    )[0]
    sibling = compute_effective_resource_decisions(
        [product, hq_remove],
        leaf_scope=ScopeRef(provider="fabrikam", scope_type="account", scope_id="account-tokyo"),
    )[0]

    assert inherited.strategy == strategy
    assert inherited.enabled is False
    assert inherited.scope_id == "hq-cousteau"
    assert inherited.source_type == "inherited"
    assert overridden.strategy == strategy
    if resource_type == "knowledge_base":
        assert overridden.enabled is False
        assert overridden.scope_id == "hq-cousteau"
        assert overridden.source_type == "inherited"
    else:
        assert overridden.enabled is True
        assert overridden.scope_id == "account-athens"
        assert overridden.source_type == "local"
    assert sibling.enabled is False
    assert sibling.scope_id == "hq-cousteau"
