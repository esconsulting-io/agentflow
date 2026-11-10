from __future__ import annotations

import json

import pytest

from framework.batch.job_store import JobMetadata
from framework.context.tool_context import build_internal_proxy_principal
from framework.execution.runtime_partition import bind_request_selected_scope, clear_request_selected_scope
from framework.execution.runtime_scope_snapshot import RuntimeScopeSnapshot, require_runtime_scope_snapshot
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id


def test_queued_scope_snapshot_restores_the_proxy_principal_without_credentials() -> None:
    scope_path = ({"provider": "bridge", "scopeType": "account", "scopeId": "account-17"},)
    effective_config = {"settings": {"model": {"selectedChatAgentId": "agent-17"}}}
    runtime_context = {"provider": "bridge", "scopePath": list(scope_path), "effectiveConfig": effective_config}
    source = authenticated_principal_fixture(
        user_id=canonical_test_user_id("runtime-user"),
        tenant_name="tenant-a",
        runtime_provider="bridge",
        runtime_scope_path=({**scope_path[0], "displayName": "Account 17", "metadata": {"region": "west"}},),
        runtime_effective_config=effective_config,
        runtime_context=runtime_context,
        raw_token="must-not-be-serialized",
    )
    snapshot = RuntimeScopeSnapshot.capture(source)
    assert snapshot is not None
    metadata = json.loads(JobMetadata("tool_async", runtime_scope_snapshot=snapshot).to_json())
    restored = require_runtime_scope_snapshot(metadata, owner="test job")
    assert restored == snapshot

    proxy = build_internal_proxy_principal(
        tenant_id="tenant-a",
        user_id=source.user_id,
        runtime_scope_snapshot=restored,
    )

    assert proxy.runtime_provider == "bridge"
    assert proxy.runtime_scope_path == scope_path
    assert proxy.runtime_effective_config == effective_config
    assert proxy.runtime_context == runtime_context
    assert proxy.raw_token is None
    assert "must-not-be-serialized" not in json.dumps(metadata)


def test_legacy_jobs_without_scope_snapshot_fail_closed_and_unscoped_is_explicit() -> None:
    with pytest.raises(ValueError, match="legacy queued work cannot run safely"):
        require_runtime_scope_snapshot({}, owner="tool_async job")

    assert require_runtime_scope_snapshot({"runtime_scope_snapshot": None}, owner="unscoped test job") is None


def test_scope_snapshot_rejects_malformed_paths() -> None:
    with pytest.raises(ValueError, match="exact scope reference"):
        RuntimeScopeSnapshot.from_payload(
            {
                "runtime_provider": "bridge",
                "runtime_scope_path": [{"provider": "bridge", "scopeType": "account"}],
                "runtime_effective_config": {},
                "runtime_context": {},
            }
        )


def test_scope_snapshot_rejects_mixed_provider_path() -> None:
    with pytest.raises(ValueError, match="must match the scope path provider"):
        RuntimeScopeSnapshot.from_payload(
            {
                "runtime_provider": "bridge",
                "runtime_scope_path": [
                    {"provider": "bridge", "scopeType": "account", "scopeId": "account-a"},
                    {"provider": "other", "scopeType": "workspace", "scopeId": "workspace-b"},
                ],
                "runtime_effective_config": {},
                "runtime_context": {},
            }
        )


def test_scope_snapshot_captures_verified_request_selected_scope() -> None:
    principal = authenticated_principal_fixture(
        user_id=canonical_test_user_id("selected-scope-user"),
        tenant_name="tenant-a",
    )
    selected_principal = principal.model_copy(
        update={
            "runtime_provider": "bridge",
            "runtime_scope_path": ({"provider": "bridge", "scopeType": "account", "scopeId": "account-42"},),
        }
    )
    bind_request_selected_scope(selected_principal)
    try:
        snapshot = RuntimeScopeSnapshot.capture(principal)
    finally:
        clear_request_selected_scope()

    assert snapshot is not None
    assert snapshot.runtime_provider == "bridge"
    assert snapshot.runtime_scope_path == ({"provider": "bridge", "scopeType": "account", "scopeId": "account-42"},)
