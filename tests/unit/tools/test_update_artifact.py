"""Only a persisted, scoped artifact revision may produce a save confirmation."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from framework.artifacts.json_contract import canonical_json_hash
from framework.artifacts.specs import ArtifactContentValidationError
from framework.context.tool_context import clear_context
from framework.database.base import ArtifactContentConflict, ArtifactData
from framework.exceptions import ToolError
from framework.tools.runtime_context import build_tool_runtime_context
from tests.fixtures.principals import authenticated_principal_fixture, set_full_context_fixture
from tools.internal.update_artifact import update_artifact


@pytest.fixture
def revision(monkeypatch):
    clear_context()
    import tools.internal.update_artifact as module

    current = ArtifactData(
        id="art_revision",
        conversation_id="conv_revision",
        artifact_type="report",
        content={"title": "Original", "content": "Unchanged evidence — café"},
    )
    storage = SimpleNamespace(
        verify_conversation_access=AsyncMock(return_value=True),
        load=AsyncMock(return_value=current),
        save=AsyncMock(
            side_effect=lambda *args, **_kwargs: ArtifactData(
                id=current.id,
                conversation_id=current.conversation_id,
                artifact_type=current.artifact_type,
                content=args[1],
                state=args[2],
            )
        ),
        catalog=AsyncMock(return_value=[SimpleNamespace(id="report-type", name="report")]),
    )
    monkeypatch.setattr(module.ArtifactService, "get_artifact", storage.load)
    monkeypatch.setattr(module.ArtifactService, "update_artifact_content_state_with_context", storage.save)
    monkeypatch.setattr(module, "get_database", AsyncMock(return_value=storage))
    monkeypatch.setattr(module, "list_artifacts", storage.catalog)
    runtime = build_tool_runtime_context(
        call_id="call_revision",
        conversation_id="conv_revision",
        message_id="part_revision",
        agent_id="agent_revision",
        user_id="writer",
    )
    yield current, storage, runtime
    clear_context()


async def test_saved_revision_emits_the_persisted_panel_snapshot_and_confirmation(revision):
    current, storage, runtime = revision
    content = {**current.content, "title": "Revised"}
    snapshot = canonical_json_hash(current.content)
    events = [event async for event in update_artifact(current.id, snapshot, content, runtime=runtime)]
    storage.save.assert_awaited_once_with(
        current.id,
        content,
        {"stream_status": "complete"},
        "part_revision",
        expected_content_hash=snapshot,
    )
    assert events[0]["type"] == "artifact_result_delta"
    assert events[0]["artifact_id"] == current.id
    assert events[0]["content"] == content
    assert events[1] == {
        "saved": True,
        "artifact_ids": [current.id],
        "artifact_type": "report",
        "content_hash": canonical_json_hash(content),
    }
    storage.verify_conversation_access.assert_awaited_once_with(
        "conv_revision", "writer", required_access_level="editor"
    )


@pytest.mark.parametrize(
    "condition",
    ["read_only", "other_conversation", "unassigned", "tool_owned", "internal", "conflict", "invalid_content"],
)
async def test_failed_revision_cannot_emit_a_live_delta_or_save_confirmation(revision, condition):
    current, storage, runtime = revision
    if condition == "read_only":
        storage.verify_conversation_access.return_value = False
    elif condition == "other_conversation":
        current.conversation_id = "conv_other"
    elif condition == "unassigned":
        storage.catalog.return_value = []
    elif condition == "tool_owned":
        current.artifact_type = "model_council"
        storage.catalog.return_value = [SimpleNamespace(id="council-type", name="model_council")]
    elif condition == "internal":
        current.artifact_type = "approval_request"
        storage.catalog.return_value = [SimpleNamespace(id="approval-type", name="approval_request")]
    elif condition == "conflict":
        storage.save.side_effect = ArtifactContentConflict("Artifact content changed.")
    else:
        storage.save.side_effect = ArtifactContentValidationError(
            "report", [{"loc": ("content", "image", "file_id"), "msg": "Attachment is unavailable in this chat."}]
        )
    events = []
    with pytest.raises(ToolError) as error:
        async for event in update_artifact(current.id, "0" * 64, {"title": "Revised"}, runtime=runtime):
            events.append(event)
    assert events == []
    assert (
        error.value.error_type
        == {
            "read_only": "ArtifactWriteForbidden",
            "other_conversation": "ArtifactNotFound",
            "unassigned": "ArtifactNotEditable",
            "tool_owned": "ArtifactNotEditable",
            "internal": "ArtifactNotEditable",
            "conflict": "ArtifactContentChanged",
            "invalid_content": "ArtifactContentInvalid",
        }[condition]
    )
    if condition == "invalid_content":
        assert error.value.message == (
            "Artifact content is invalid. Correct these fields before retrying:\n"
            "content.image.file_id: Attachment is unavailable in this chat."
        )
    if condition not in {"conflict", "invalid_content"}:
        storage.save.assert_not_awaited()


async def test_signed_artifact_policy_denial_cannot_be_bypassed_by_an_assigned_type(revision):
    current, storage, runtime = revision
    principal = authenticated_principal_fixture(
        user_id="writer",
        tenant_name="qa",
        runtime_provider="external",
        runtime_scope_path=({"provider": "external", "scopeType": "account", "scopeId": "a1"},),
        runtime_context={
            "effectiveConfigDetail": {
                "resourceDecisions": [
                    {
                        "version": "v1",
                        "registered": True,
                        "strategy": "catalog",
                        "resourceType": "artifact_type",
                        "resourceId": "report-type",
                        "bindingAction": "remove",
                        "enabled": False,
                        "scopeType": "hq_account",
                        "scopeId": "hq-1",
                    }
                ]
            }
        },
        token_claims={"policy_snapshot_digest": "denied-report"},
    )
    set_full_context_fixture(bearer_token=None, tenant_id="qa", user_id=principal.user_id, auth_principal=principal)
    with pytest.raises(ToolError) as error:
        _ = [event async for event in update_artifact(current.id, "0" * 64, {}, runtime=runtime)]
    assert error.value.error_type == "ArtifactNotEditable"
    storage.save.assert_not_awaited()
