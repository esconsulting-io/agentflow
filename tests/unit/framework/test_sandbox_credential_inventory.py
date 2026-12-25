"""Retirement evidence cannot expose saved source or certify an unread/stale tool revision."""

import hashlib
import json
from unittest.mock import AsyncMock

import pytest

from agentflow_core.scripts.sandbox_credential_inventory import inventory_rows, reviewed_inventory


def _row(tool_id, code, **overrides):
    return {
        "tool_id": tool_id,
        "source": "custom",
        "available": True,
        "archived_at": None,
        "active_assignments": 1,
        "function_code": code,
        "configuration": {},
        "extra_metadata": {},
        **overrides,
    }


def _review(report, decision="no_raw_access"):
    return {
        "version": 1,
        "inventory_sha256": report["inventory_sha256"],
        "reviewed_by": "fixture-reviewer",
        "change_id": "fixture-change",
        "tools": [
            {
                "tool_id": item["tool_id"],
                "source_sha256": item.get("source_sha256"),
                "decision": decision,
                "evidence": "fixture-only review",
            }
            for item in report["tools"]
        ],
    }


async def test_report_classifies_inline_source_without_returning_source_credentials_or_free_text():
    source = 'const key = "FICTIONAL-SECRET-NOT-A-CREDENTIAL"; return integration.credential("fixture_api");'
    report = await inventory_rows([_row("tool-a", source)], tenant="tenant-a")
    assert report["tools"][0]["raw_credential_reference"] is True
    assert report["tools"][0]["source_sha256"] == hashlib.sha256(source.encode()).hexdigest()
    assert report["source_complete"] is True
    assert report["review_required"] is True
    encoded = json.dumps(report)
    assert source not in encoded
    assert "FICTIONAL-SECRET-NOT-A-CREDENTIAL" not in encoded
    assert "fixture_api" not in encoded


async def test_shared_toolkit_blob_is_read_once_and_unread_source_blocks_retirement():
    source = 'export async function first() { return integration.client("fixture_api").get("/items"); }'
    digest = hashlib.sha256(source.encode()).hexdigest()
    metadata = {"module_sha256": digest, "module_s3_key": "private-object-key"}
    rows = [_row(f"tool-{index}", "", source="toolkit", extra_metadata=metadata) for index in range(30)]
    loader = AsyncMock(return_value=source)
    report = await inventory_rows(rows, module_loader=loader, tenant="tenant-a")
    loader.assert_awaited_once_with(metadata)
    assert len(report["tools"]) == 30
    assert {item["source_status"] for item in report["tools"]} == {"inspected"}
    assert "private-object-key" not in json.dumps(report)
    unread = await inventory_rows(rows, tenant="tenant-a")
    assert unread["source_complete"] is False
    assert reviewed_inventory(unread, _review(unread))["retirement_eligible_for_requested_tenant"] is False


async def test_exact_source_review_becomes_invalid_after_source_or_assignment_changes():
    first = await inventory_rows(
        [_row("tool-a", 'return integration.client("fixture_api").get("/first");')], tenant="tenant-a"
    )
    manifest = _review(first, "migrated_to_host_client")
    assert reviewed_inventory(first, manifest)["retirement_eligible_for_requested_tenant"] is True
    changed = await inventory_rows(
        [_row("tool-a", 'return integration.client("fixture_api").get("/second");')], tenant="tenant-a"
    )
    assert reviewed_inventory(changed, manifest) == {
        "review_complete": False,
        "retirement_eligible_for_requested_tenant": False,
        "review_error": "stale_or_invalid_review",
    }
    active = await inventory_rows([_row("tool-a", "return 1;")], tenant="tenant-a")
    assert reviewed_inventory(active, _review(active, "retired"))["review_error"] == "tool_not_retired"


async def test_module_integrity_and_diagnostics_do_not_expose_storage_or_source():
    metadata = {"module_sha256": "a" * 64, "module_s3_key": "private-object-key"}
    rows = [_row("tool-a", "", source="toolkit", extra_metadata=metadata)]
    mismatch = await inventory_rows(rows, module_loader=AsyncMock(return_value="different source"), tenant="tenant-a")
    assert mismatch["tools"][0]["source_status"] == "module_integrity_mismatch"
    unavailable = await inventory_rows(
        rows, module_loader=AsyncMock(side_effect=RuntimeError("FICTIONAL-PRIVATE-DIAGNOSTIC")), tenant="tenant-a"
    )
    assert unavailable["tools"][0]["error_type"] == "RuntimeError"
    assert "FICTIONAL-PRIVATE-DIAGNOSTIC" not in json.dumps(unavailable)


@pytest.mark.parametrize("approved", [False, True])
async def test_review_command_exit_status_refuses_incomplete_retirement_evidence(
    monkeypatch, tmp_path, capsys, approved
):
    import sys

    from agentflow_core.scripts import sandbox_credential_inventory as command

    report = await inventory_rows(
        [_row("tool-a", 'return integration.client("fixture_api").get("/items");')], tenant="tenant-a"
    )
    manifest = _review(report, "migrated_to_host_client")
    if not approved:
        manifest["inventory_sha256"] = "stale"
    path = tmp_path / "review.json"
    path.write_text(json.dumps(manifest))
    monkeypatch.setattr(command, "inventory_tenant", AsyncMock(return_value=report))
    monkeypatch.setattr(sys, "argv", ["inventory", "--tenant", "tenant-a", "--review-manifest", str(path)])
    assert await command._main() == (0 if approved else 1)
    assert json.loads(capsys.readouterr().out)["tenants"][0]["review_complete"] is approved


async def test_review_receipt_is_bound_to_tenant_and_execution_permissions():
    code = 'return integration.client("fixture_api").get("/items");'
    first = await inventory_rows([_row("tool-a", code)], tenant="tenant-a")
    manifest = _review(first, "migrated_to_host_client")
    other_tenant = await inventory_rows([_row("tool-a", code)], tenant="tenant-b")
    changed_permissions = await inventory_rows(
        [_row("tool-a", code, configuration={"network_allowlist": ["api.example.com"]})], tenant="tenant-a"
    )
    for report in (other_tenant, changed_permissions):
        assert reviewed_inventory(report, manifest)["retirement_eligible_for_requested_tenant"] is False
        assert reviewed_inventory(report, manifest)["review_error"] == "stale_or_invalid_review"
