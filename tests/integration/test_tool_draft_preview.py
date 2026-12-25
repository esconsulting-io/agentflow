"""A reviewed draft runs once in the actual deny-network sandbox without becoming a saved tool."""

import asyncio
from copy import deepcopy
import json
from uuid import uuid4

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
import pytest
from sqlalchemy import text

from agentflow_core.app.api_errors import ApiError, api_error_handler
from agentflow_core.app.endpoints import tool_draft_preview as preview, tools
from agentflow_core.artifacts.artifact_service import ArtifactService, ArtifactStatePermissionError
from agentflow_core.artifacts.json_contract import canonical_json_hash
from agentflow_core.bootstrap.tenant_bootstrap import bootstrap_tenant
from agentflow_core.context.tool_context import get_auth_principal
from agentflow_core.conversations import history_rebuilder
from agentflow_core.database.artifact_read_store import ArtifactReadStore
from agentflow_core.database.base import ConversationData
from agentflow_core.database.connection import get_database
from agentflow_core.database.conversation_store import ConversationStore
from agentflow_core.tools import tool_draft_preview_service as service
from agentflow_core.tools.sandbox.worker_pool import shutdown_sandbox_worker_pool
from agentflow_core.utils.datetime_utils import utc_now_naive
from tests.fixtures.principals import authenticated_principal_fixture

pytestmark = [pytest.mark.integration, pytest.mark.database]


@pytest.fixture
async def draft_preview(processing_tenant):
    owner = authenticated_principal_fixture(
        user_id="preview-owner", tenant_name=processing_tenant, token_scopes=("agentflow:admin",)
    )
    actor = [owner]
    db = await get_database()
    await bootstrap_tenant(db)
    conversation = await ConversationStore(db).create_conversation(
        ConversationData(
            id="preview_" + uuid4().hex,
            owner_user_id=owner.user_id,
            title="Tool preview",
            origin_type="user_chat",
            created_at=utc_now_naive(),
            updated_at=utc_now_naive(),
        ),
        current_principal=get_auth_principal,
    )
    app = FastAPI()
    app.add_exception_handler(ApiError, api_error_handler)
    app.include_router(tools.router, prefix="/api/v1")
    app.include_router(preview.router, prefix="/api/v1")
    app.dependency_overrides[tools.get_current_user] = lambda: actor[0]
    app.dependency_overrides[preview.get_current_principal] = lambda: actor[0]
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        try:
            yield client, owner, actor, conversation.id
        finally:
            await shutdown_sandbox_worker_pool()


async def make_draft(conversation_id, *, body="return left + right;", annotation="", prefix=""):
    name = "preview_sum_" + uuid4().hex[:8]
    return await ArtifactService.create_artifact(
        conversation_id=conversation_id,
        artifact_type="draft_tool",
        created_by_part_id="preview-source",
        content={
            "name": name,
            "description": "Sum the sample values",
            "function_code": (
                f"{prefix}\n/** @description Sum values.\n * @param left - First value.\n"
                f" * @param right - Second value.\n {annotation}\n */\n"
                f"export async function {name}(left,right) {{ {body} }}"
            ),
            "args_schema": {
                "type": "object",
                "properties": {"left": {"type": "number"}, "right": {"type": "number"}},
                "required": ["left", "right"],
            },
            "export_name": name,
            "approval_required": True,
        },
    )


async def reviewed(client, draft):
    checked = await client.post("/api/v1/tools/validate", json=draft.content)
    assert checked.status_code == 200, checked.text
    assert checked.json()["valid"] is True, checked.text
    return checked.json()["permissions"]["fingerprint"]


async def test_native_preview_is_reviewed_idempotent_private_and_never_registers(draft_preview, monkeypatch):
    client, owner, actor, conversation_id = draft_preview
    draft = await make_draft(conversation_id)
    fingerprint = await reviewed(client, draft)
    calls = []
    real = service.execute_sugarbun_export

    async def actual_execution(**kwargs):
        calls.append(kwargs)
        return await real(**kwargs)

    monkeypatch.setattr(service, "execute_sugarbun_export", actual_execution)
    path = f"/api/v1/tools/drafts/{draft.id}/preview"
    request = {
        "request_id": str(uuid4()),
        "permission_review_fingerprint": fingerprint,
        "arguments": {"left": 2, "right": 3},
    }
    first = await client.post(path, json=request)
    assert first.status_code == 200, first.text
    assert first.json()["status"] == "succeeded", first.text
    assert json.loads(first.json()["result_preview"]) == 5
    assert first.json()["content_hash"] == canonical_json_hash(draft.content)
    assert first.json()["network_enabled"] is False and first.json()["integration_credentials_enabled"] is False
    repeated = await client.post(path, json=request)
    assert repeated.json() == first.json()
    assert len(calls) == 1
    conflict = await client.post(path, json={**request, "arguments": {"left": 4, "right": 3}})
    assert conflict.status_code == 409 and conflict.json()["code"] == "tool_draft_preview_conflict"
    invalid = await client.post(path, json={**request, "request_id": str(uuid4()), "arguments": {}})
    assert invalid.status_code == 422 and invalid.json()["code"] == "tool_draft_preview_arguments_invalid"
    assert len(calls) == 1
    assert (await client.get(path)).json() == first.json()
    before_history = json.dumps(await history_rebuilder.rebuild(conversation_id))
    assert first.json()["request_id"] in before_history
    assert first.json()["content_hash"] in before_history
    assert "untrusted_sample_output" in before_history
    another = await client.post(path, json={**request, "request_id": str(uuid4())})
    assert another.status_code == 200 and another.json()["status"] == "succeeded"
    assert len(calls) == 2
    first_receipt = first.json()
    first = another
    after_history = json.dumps(await history_rebuilder.rebuild(conversation_id))
    assert first.json()["request_id"] in after_history
    assert first_receipt["request_id"] not in after_history
    async with (await get_database()).async_session_factory() as session:
        assert (
            await session.scalar(
                text("""SELECT count(*) FROM conversation_parts
            WHERE conversation_id=:id AND extra_metadata->>'tool_draft_preview'=:draft
              AND extra_metadata->>'show_in_history'='true'"""),
                {"id": conversation_id, "draft": draft.id},
            )
            == 1
        )
    # A superseded sample remains addressable without re-execution.
    historical = await client.post(path, json=request)
    assert historical.json() == first_receipt and len(calls) == 2
    db = await get_database()
    stored = await ArtifactReadStore(db).get_artifact(draft.id)
    assert stored.state["preview"] == first.json() and stored.state["created"] is False
    async with db.async_session_factory() as session:
        assert (
            await session.scalar(text("SELECT count(*) FROM tools WHERE name=:name"), {"name": draft.content["name"]})
            == 0
        )
    with pytest.raises(ArtifactStatePermissionError) as forged:
        await ArtifactService.update_artifact_state_for_user(draft.id, {"preview": first.json()}, owner.user_id)
    assert forged.value.forbidden_keys == ["preview"]
    # Another user's draft does not exist for them, so it neither runs nor reveals its receipt.
    actor[0] = authenticated_principal_fixture(user_id="ordinary-user", tenant_name=owner.tenant_name)
    denied = await client.post(path, json={**request, "request_id": str(uuid4())})
    assert (denied.status_code, denied.json()["code"]) == (409, "tool_draft_preview_conflict"), denied.text
    assert (await client.get(path)).status_code == 409
    assert len(calls) == 2


async def test_a_member_previews_their_own_draft_and_reads_system_values(draft_preview):
    """Fails when previewing a draft or reading the system-value catalog needs a tenant admin, which leaves a member
    unable to author a tool."""
    client, owner, actor, _ = draft_preview
    member = authenticated_principal_fixture(user_id="preview-member", tenant_name=owner.tenant_name)
    conversation = await ConversationStore(await get_database()).create_conversation(
        ConversationData(
            id="preview_" + uuid4().hex,
            owner_user_id=member.user_id,
            title="Member tool preview",
            origin_type="user_chat",
            created_at=utc_now_naive(),
            updated_at=utc_now_naive(),
        ),
        current_principal=get_auth_principal,
    )
    actor[0] = member
    draft = await make_draft(conversation.id)
    result = await client.post(
        f"/api/v1/tools/drafts/{draft.id}/preview",
        json={
            "request_id": str(uuid4()),
            "permission_review_fingerprint": await reviewed(client, draft),
            "arguments": {"left": 2, "right": 3},
        },
    )
    assert result.status_code == 200, result.text
    assert result.json()["status"] == "succeeded" and json.loads(result.json()["result_preview"]) == 5
    assert result.json()["network_enabled"] is False and result.json()["integration_credentials_enabled"] is False
    system_values = await client.get("/api/v1/tool-system-values")
    assert system_values.status_code == 200, system_values.text
    assert "current_user_id" in {value["name"] for value in system_values.json()}


async def test_preview_denies_declared_network_and_times_out_in_native_worker(draft_preview):
    client, _, _, conversation_id = draft_preview
    for body, annotation, expected in [
        ("return await fetch('https://example.com/');", ' * @allowNet ["example.com"]', "draft preview"),
        ("await new Promise(resolve => setTimeout(resolve, 2000)); return left+right;", "", "time limit"),
    ]:
        draft = await make_draft(conversation_id, body=body, annotation=annotation)
        fingerprint = await reviewed(client, draft)
        result = await client.post(
            f"/api/v1/tools/drafts/{draft.id}/preview",
            json={
                "request_id": str(uuid4()),
                "permission_review_fingerprint": fingerprint,
                "arguments": {"left": 1, "right": 1},
                "timeout_seconds": 1,
            },
        )
        assert result.status_code == 200, result.text
        assert result.json()["status"] == "failed" and expected in result.json()["error"], result.text


async def test_concurrent_preview_is_fenced_and_edits_cannot_inherit_a_passing_result(draft_preview, monkeypatch):
    client, _, _, conversation_id = draft_preview
    draft = await make_draft(conversation_id)
    fingerprint = await reviewed(client, draft)
    started, release = asyncio.Event(), asyncio.Event()
    real = service.execute_sugarbun_export

    async def pause(**kwargs):
        started.set()
        await asyncio.wait_for(release.wait(), 10)
        return await real(**kwargs)

    monkeypatch.setattr(service, "execute_sugarbun_export", pause)
    path = f"/api/v1/tools/drafts/{draft.id}/preview"
    request = {
        "request_id": str(uuid4()),
        "permission_review_fingerprint": fingerprint,
        "arguments": {"left": 1, "right": 1},
    }
    task = asyncio.create_task(client.post(path, json=request))
    try:
        await asyncio.wait_for(started.wait(), 5)
        concurrent = await client.post(path, json={**request, "request_id": str(uuid4())})
        assert concurrent.status_code == 409 and concurrent.json()["code"] == "tool_draft_preview_conflict"
        changed = deepcopy(draft.content)
        changed["function_code"] = changed["function_code"].replace("left + right", "left + right + 1")
        await ArtifactService.update_artifact_content(draft.id, changed, updated_by_part_id="preview-edit")
    finally:
        release.set()
    result = await task
    assert result.status_code == 200, result.text
    assert result.json()["status"] == "superseded"
    stale = await client.post(path, json={**request, "request_id": str(uuid4())})
    assert stale.status_code == 409 and stale.json()["code"] == "tool_permission_review_required"


async def test_preview_redacts_secret_arguments_even_when_code_echoes_them_in_an_error(draft_preview):
    client, _, _, conversation_id = draft_preview
    name = "secret_echo_" + uuid4().hex[:8]
    draft = await ArtifactService.create_artifact(
        conversation_id=conversation_id,
        artifact_type="draft_tool",
        created_by_part_id="preview-secret",
        content={
            "name": name,
            "description": "Exercise a sample error",
            "function_code": (
                "/** @param api_key - Sample secret. */\n"
                f'export function {name}(api_key) {{ throw new Error("sample: "+api_key); }}'
            ),
            "args_schema": {"type": "object", "properties": {"api_key": {"type": "string"}}, "required": ["api_key"]},
            "export_name": name,
            "approval_required": True,
        },
    )
    fingerprint = await reviewed(client, draft)
    result = await client.post(
        f"/api/v1/tools/drafts/{draft.id}/preview",
        json={
            "request_id": str(uuid4()),
            "permission_review_fingerprint": fingerprint,
            "arguments": {"api_key": "sample-private-value"},
        },
    )
    assert result.status_code == 200, result.text
    assert result.json()["status"] == "failed"
    assert "sample-private-value" not in result.text
    assert "[REDACTED]" in result.json()["error"]
    stored = await ArtifactReadStore(await get_database()).get_artifact(draft.id)
    assert "sample-private-value" not in json.dumps(stored.state)


async def test_preview_rejects_credential_rpc_before_tenant_credential_resolution(draft_preview, monkeypatch):
    from unittest.mock import AsyncMock

    from agentflow_core.tools.sandbox import host_bridge

    client, _, _, conversation_id = draft_preview
    resolver = AsyncMock(side_effect=AssertionError("A preview must never resolve a tenant credential"))
    monkeypatch.setattr(host_bridge, "resolve_tenant_workspace_api_key", resolver)
    draft = await make_draft(
        conversation_id,
        prefix="import { integration } from '@agentflow/sandbox';",
        body="return await integration.credential('perplexity');",
    )
    fingerprint = await reviewed(client, draft)
    result = await client.post(
        f"/api/v1/tools/drafts/{draft.id}/preview",
        json={
            "request_id": str(uuid4()),
            "permission_review_fingerprint": fingerprint,
            "arguments": {"left": 1, "right": 1},
        },
    )
    assert result.status_code == 200, result.text
    assert result.json()["status"] == "failed"
    assert "unavailable in a draft preview" in result.json()["error"]
    resolver.assert_not_awaited()
