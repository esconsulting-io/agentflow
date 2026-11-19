from __future__ import annotations

from datetime import datetime, timezone
import json

import pytest

from scripts import kb_owner_inventory as inventory_module
from scripts.kb_owner_inventory import (
    ManifestApplyError,
    OwnerInventoryError,
    _canonical_manifest,
    _load_manifest,
    classify_kb_row,
    validate_manifest_coverage,
)

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def _unknown_row(**overrides: object) -> dict[str, object]:
    row: dict[str, object] = {
        "kb_id": "10000000-0000-4000-8000-000000000099",
        "available": True,
        "is_active": True,
        "updated_at": datetime(2026, 9, 10, tzinfo=timezone.utc),
        "owner_provider": None,
        "owner_scope_type": None,
        "owner_scope_id": None,
        "owner_classification_receipt": None,
        "owner_quarantine_receipt": None,
        "extra_metadata": {},
    }
    row.update(overrides)
    return row


def test_missing_owner_is_unknown_even_for_system_or_bound_rows() -> None:
    assert classify_kb_row(_unknown_row(extra_metadata={"managed_by": "system_kb"})) == "unknown"
    assert classify_kb_row(_unknown_row(binding_scopes=[{"scope_type": "product"}])) == "unknown"


def test_guarded_assignment_rejects_entire_manifest_before_opening_write_connections() -> None:
    from unittest.mock import Mock

    from framework.plugins.registry import plugin_registry

    class GuardedResolver:
        async def resolve_scope_path(self, *, principal, scope):
            return None

        async def validate_scope_writes_in_session(self, *, session, requests):
            raise AssertionError("The synchronous tool must not invoke an AsyncSession guard")

    snapshot = plugin_registry.snapshot()
    connector = Mock(side_effect=AssertionError("No batch may start before guarded assignment preflight"))
    try:
        plugin_registry.register_provider("scope_resolver", "guarded-inventory", GuardedResolver())
        manifest, digest = _canonical_manifest(
            {
                "version": 1,
                "reviewed_by": "reviewer",
                "change_id": "test",
                "classifications": [
                    {
                        "tenant": tenant,
                        "kb_id": f"10000000-0000-4000-8000-00000000000{index}",
                        "action": "assign",
                        "owner": {"provider": provider, "scope_type": "product", "scope_id": "node"},
                        "evidence": "Reviewed declaration",
                        "expected_updated_at": "2026-09-10T00:00:00+00:00",
                    }
                    for index, (tenant, provider) in enumerate((("first", "legacy"), ("second", "guarded-inventory")))
                ],
            }
        )
        with pytest.raises(OwnerInventoryError, match="transactional scope validation"):
            inventory_module.apply_manifest(manifest, digest, env={}, connector=connector, batch_size=1)
        connector.assert_not_called()
    finally:
        plugin_registry.restore(snapshot)


def test_only_explicit_quarantine_or_complete_owner_resolves_unknown() -> None:
    assert (
        classify_kb_row(
            _unknown_row(
                available=False,
                owner_quarantine_receipt={
                    "manifest_digest": "a" * 64,
                    "reviewed_by": "security@example.test",
                    "change_id": "SEC-123",
                    "evidence": "Reviewed inventory",
                    "reason": "No trustworthy owner evidence",
                },
            )
        )
        == "quarantined"
    )
    assert (
        classify_kb_row(
            _unknown_row(
                owner_provider="fabrikam",
                owner_scope_type="account",
                owner_scope_id="downtown",
            )
        )
        == "owned"
    )
    assert classify_kb_row(_unknown_row(owner_provider="fabrikam")) == "invalid"
    assert (
        classify_kb_row(_unknown_row(available=False, owner_quarantine_receipt={"manifest_digest": "forged"}))
        == "unknown"
    )


def test_manifest_requires_review_metadata_and_exact_owner_tuple() -> None:
    manifest, digest = _canonical_manifest(
        {
            "version": 1,
            "reviewed_by": "security@example.test",
            "change_id": "SEC-123",
            "classifications": [
                {
                    "tenant": "demo_bms",
                    "kb_id": "10000000-0000-4000-8000-000000000099",
                    "action": "assign",
                    "owner": {
                        "provider": "fabrikam",
                        "scope_type": "product",
                        "scope_id": "demo-bms",
                    },
                    "evidence": "Reviewed system declaration and deployment record",
                    "expected_updated_at": "2026-09-10T00:00:00+00:00",
                }
            ],
        }
    )

    assert manifest["classifications"][0]["owner"]["scope_type"] == "product"
    assert len(digest) == 64
    with pytest.raises(OwnerInventoryError, match="owner.scope_id"):
        _canonical_manifest(
            {
                **manifest,
                "classifications": [
                    {
                        **manifest["classifications"][0],
                        "owner": {"provider": "fabrikam", "scope_type": "product"},
                    }
                ],
            }
        )

    with pytest.raises(OwnerInventoryError, match="version"):
        _canonical_manifest({**manifest, "version": True})
    with pytest.raises(OwnerInventoryError, match="unknown fields"):
        _canonical_manifest({**manifest, "unreviewed": True})
    with pytest.raises(OwnerInventoryError, match="unknown fields"):
        _canonical_manifest(
            {
                **manifest,
                "classifications": [{**manifest["classifications"][0], "unexpected": "value"}],
            }
        )


def test_manifest_loader_rejects_duplicate_json_keys(tmp_path) -> None:
    path = tmp_path / "manifest.json"
    path.write_text('{"version":1,"reviewed_by":"one","reviewed_by":"two","change_id":"SEC-1","classifications":[]}')

    with pytest.raises(OwnerInventoryError, match="duplicate JSON key: reviewed_by"):
        _load_manifest(path)


def test_cli_preserves_committed_apply_results_when_post_failure_audit_fails(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    kb_id = "10000000-0000-4000-8000-000000000099"
    path = tmp_path / "manifest.json"
    path.write_text(
        json.dumps(
            {
                "version": 1,
                "reviewed_by": "security@example.test",
                "change_id": "SEC-123",
                "classifications": [
                    {
                        "tenant": "demo_bms",
                        "kb_id": kb_id,
                        "action": "quarantine",
                        "reason": "No trustworthy owner evidence",
                        "evidence": "Reviewed inventory",
                        "expected_updated_at": "2026-09-10T00:00:00+00:00",
                    }
                ],
            }
        )
    )
    report = {
        "tenant": "demo_bms",
        "ok_for_strict_read": False,
        "ok_for_strict_create": True,
        "unclassified_kb_ids": [kb_id],
        "knowledge_bases": [{"kb_id": kb_id, "classification": "unknown"}],
    }
    audit_calls = 0

    def fake_audit(*_args, **_kwargs):
        nonlocal audit_calls
        audit_calls += 1
        if audit_calls == 1:
            return [report]
        raise ConnectionError("private database host")

    def fail_after_commit(*_args, **_kwargs):
        raise ManifestApplyError(
            "manifest apply failed for tenant=demo_bms: connection lost",
            [{"tenant": "demo_bms", "applied": 1, "already_applied": 0}],
        )

    monkeypatch.setattr(inventory_module, "_audit", fake_audit)
    monkeypatch.setattr(inventory_module, "apply_manifest", fail_after_commit)

    assert inventory_module.main(["--tenant", "demo_bms", "--manifest", str(path), "--apply"]) == 1
    output = json.loads(capsys.readouterr().out)
    assert output["apply"] == [{"tenant": "demo_bms", "applied": 1, "already_applied": 0}]
    assert output["manifest_digest"]
    assert output["post_failure_audit_error"] == "ConnectionError: post-failure audit failed"


def test_cli_loads_extension_kb_declarations_before_inventory(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from framework.extensions import AgentFlowExtension
    from framework.extensions.registry import LoadedExtension, extension_registry

    extension_kb_id = "10000000-0000-4000-8000-000000000088"
    content_root = tmp_path / "extension_content"
    template_dir = content_root / "knowledge_bases" / "parking_policy"
    template_dir.mkdir(parents=True)
    (template_dir / "KB.yaml").write_text(
        f"""
schema_version: 1
kind: knowledge_base_template
id: {extension_kb_id}
name: Extension Parking Policy
description: Product-wide policy declared by the configured extension.
tenants: [demo_bms]
agents: [MainAgent]
source:
  type: file
  path: ../parking-policy.txt
""".lstrip(),
        encoding="utf-8",
    )
    snapshot = extension_registry.snapshot()
    load_calls: list[str] = []

    def load_extensions():
        load_calls.append("loaded")
        extension_registry.register(
            LoadedExtension(
                module_name="test_inventory_extension",
                descriptor=AgentFlowExtension(
                    id="inventory-test",
                    version="1.0.0",
                    content_root=content_root,
                ),
            )
        )

    def audit(tenants, **_kwargs):
        assert tenants == ["demo_bms"]
        assert extension_kb_id in inventory_module._declared_system_kb_ids("demo_bms")
        return [
            {
                "tenant": "demo_bms",
                "ok_for_strict_read": True,
                "ok_for_strict_create": True,
                "unclassified_kb_ids": [],
                "knowledge_bases": [],
            }
        ]

    monkeypatch.setattr("framework.extensions.loader.load_configured_extensions", load_extensions)
    monkeypatch.setattr(inventory_module, "_audit", audit)
    try:
        assert inventory_module.main(["--tenant", "demo_bms"]) == 0
    finally:
        extension_registry.restore(snapshot)

    assert load_calls == ["loaded"]
    assert json.loads(capsys.readouterr().out)["ok"] is True


def test_manifest_must_cover_every_unknown_exactly_and_accept_matching_replay() -> None:
    manifest = {
        "classifications": [
            {
                "tenant": "demo_bms",
                "kb_id": "kb-unknown",
                "action": "quarantine",
            }
        ]
    }
    reports = [
        {
            "tenant": "demo_bms",
            "unclassified_kb_ids": ["kb-unknown"],
            "knowledge_bases": [{"kb_id": "kb-unknown", "classification": "unknown"}],
        }
    ]
    validate_manifest_coverage(manifest, reports, "digest")

    with pytest.raises(OwnerInventoryError, match="coverage mismatch"):
        validate_manifest_coverage({"classifications": []}, reports, "digest")
    with pytest.raises(OwnerInventoryError, match="coverage mismatch"):
        validate_manifest_coverage(
            {
                "classifications": [
                    {"tenant": "demo_bms", "kb_id": "kb-unknown", "action": "quarantine"},
                    {"tenant": "demo_bms", "kb_id": "kb-extra", "action": "quarantine"},
                ]
            },
            reports,
            "digest",
        )

    replay_manifest = {
        "classifications": [
            {
                "tenant": "demo_bms",
                "kb_id": "kb-owned",
                "action": "assign",
                "owner": {"provider": "fabrikam", "scope_type": "account", "scope_id": "downtown"},
            }
        ]
    }
    replay_reports = [
        {
            "tenant": "demo_bms",
            "unclassified_kb_ids": [],
            "knowledge_bases": [
                {
                    "kb_id": "kb-owned",
                    "classification": "owned",
                    "owner": replay_manifest["classifications"][0]["owner"],
                    "classification_manifest_digest": "digest",
                }
            ],
        }
    ]
    validate_manifest_coverage(replay_manifest, replay_reports, "digest")
    with pytest.raises(OwnerInventoryError, match="coverage mismatch"):
        validate_manifest_coverage(replay_manifest, replay_reports, "other-digest")


def test_manifest_assignment_must_match_active_binding_evidence() -> None:
    manifest = {
        "classifications": [
            {
                "tenant": "demo_bms",
                "kb_id": "kb-unknown",
                "action": "assign",
                "owner": {"provider": "fabrikam", "scope_type": "account", "scope_id": "downtown"},
            }
        ]
    }
    reports = [
        {
            "tenant": "demo_bms",
            "unclassified_kb_ids": ["kb-unknown"],
            "knowledge_bases": [
                {
                    "kb_id": "kb-unknown",
                    "classification": "unknown",
                    "evidence": {
                        "binding_scopes": [
                            {
                                "provider": "fabrikam",
                                "scope_type": "account",
                                "scope_id": "airport",
                                "binding_action": "add",
                            }
                        ]
                    },
                }
            ],
        }
    ]

    with pytest.raises(OwnerInventoryError, match="coverage mismatch"):
        validate_manifest_coverage(manifest, reports, "digest")
