"""Only a persisted, scoped artifact revision may produce a save confirmation."""

from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from agentflow_core.artifacts.json_contract import canonical_json_hash
from agentflow_core.artifacts.specs import ArtifactContentValidationError
from agentflow_core.bundled.tools.internal.update_artifact import update_artifact
from agentflow_core.context.tool_context import clear_context
from agentflow_core.database.base import ArtifactContentConflict, ArtifactData
from agentflow_core.exceptions import ToolError
from agentflow_core.tools.runtime_context import build_tool_runtime_context
from tests.fixtures.artifact_contracts import MINIMAL_CONTENT_BY_TYPE
from tests.fixtures.principals import authenticated_principal_fixture, set_full_context_fixture


@pytest.fixture
def revision(monkeypatch):
    clear_context()
    import agentflow_core.bundled.tools.internal.update_artifact as module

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
    monkeypatch.setattr(module, "ConversationGrantStore", lambda owner: owner)
    monkeypatch.setattr(module, "get_database", AsyncMock(return_value=storage))
    monkeypatch.setattr("agentflow_core.runtime_resources.artifacts.list_runtime_artifacts", storage.catalog)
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
        server_managed_write=False,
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
        async for event in update_artifact(
            current.id, canonical_json_hash(current.content), {"title": "Revised"}, runtime=runtime
        ):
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
            "Artifact content is invalid. Fields to correct:\n"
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


async def test_generated_preparation_failure_is_structured_and_never_saved(revision):
    artifact_type = "draft_email"
    current, storage, runtime = revision
    current.artifact_type = artifact_type
    current.content = deepcopy(MINIMAL_CONTENT_BY_TYPE[artifact_type])
    storage.catalog.return_value = [SimpleNamespace(id="generated-type", name=artifact_type)]
    persist = storage.save
    content = deepcopy(MINIMAL_CONTENT_BY_TYPE[artifact_type])
    content["attachments"] = [{"art_id": " art_invalid"}]
    emitted = []
    with pytest.raises(ToolError) as error:
        async for event in update_artifact(current.id, canonical_json_hash(current.content), content, runtime=runtime):
            emitted.append(event)
    assert error.value.error_type == "ArtifactContentInvalid"
    assert error.value.is_retryable is False
    assert error.value.message.startswith("Artifact content is invalid. Fields to correct:")
    assert emitted == []
    persist.assert_not_awaited()


@pytest.mark.parametrize("anchor", [None, 0.5])
@pytest.mark.parametrize("grouped", [False, True])
async def test_forecast_without_bands_returns_repair_feedback_before_save_then_accepts_corrected_join(
    revision, anchor, grouped
):
    """A browser-invalid forecast must not return saved=true to the agent (Micron chart regression)."""
    from agentflow_core.artifacts.authored_content import AuthoredArtifactContent
    from agentflow_core.models.executable import EventType

    current, storage, runtime = revision
    current.artifact_type = "chart"
    storage.catalog.return_value = [SimpleNamespace(id="chart-type", name="chart")]
    author = AuthoredArtifactContent(current.conversation_id)
    current.content = await author.prepare(
        "chart",
        {
            "kind": "line",
            "rows": [{"year": "FY2026", "actual": 0.64}],
            "label_key": "year",
            "series": [{"key": "actual", "label": "Reported"}],
        },
    )
    original = deepcopy(current.content)
    rows = [
        {"year": "FY2026", "actual": 0.64, "forecast": anchor},
        {"year": "FY2027E", "actual": None, "forecast": 0.74},
    ]
    content = {
        "kind": "line",
        "rows": rows,
        "label_key": "year",
        "series": [
            {"key": "actual", "label": "Reported", "role": "actual"},
            {"key": "forecast", "label": "Consensus", "role": "forecast"},
        ],
    }
    if grouped:
        # A valid first group must not hide the broken join in the second.
        content["group_key"] = "region"
        content["rows"] = [
            {**row, "region": "A", "forecast": 0.64 if row["year"] == "FY2026" else 0.74} for row in rows
        ] + [{**row, "region": "B"} for row in reversed(rows)]
    emitted = [
        event
        async for event in update_artifact.get().run(
            {"artifact_id": current.id, "expected_content_hash": canonical_json_hash(original), "content": content},
            runtime=runtime,
        )
    ]
    errors = [event for event in emitted if event.type == EventType.ERROR]
    assert len(errors) == 1
    assert errors[0].content["error_type"] == "ArtifactContentInvalid"
    assert (
        "forecast 'forecast' must start at the last 'actual' row with an equal value"
        in errors[0].content["error_message"]
    )
    assert not [event for event in emitted if event.type in (EventType.DELTA, EventType.END)]
    storage.save.assert_not_awaited()
    assert current.content == original

    for row in content["rows"]:
        if row["year"] == "FY2026":
            row["forecast"] = row["actual"]
    events = [
        event async for event in update_artifact(current.id, canonical_json_hash(original), content, runtime=runtime)
    ]
    assert events[0]["content"]["dataset"]["rows"] == content["rows"]
    assert events[1]["saved"] is True
    storage.save.assert_awaited_once()


@pytest.mark.parametrize("stale", [False, True])
async def test_generated_revision_prepares_attachments_only_for_current_snapshot(revision, monkeypatch, stale):
    current, storage, runtime = revision
    current.artifact_type = "draft_email"
    current.content = deepcopy(MINIMAL_CONTENT_BY_TYPE["draft_email"])
    storage.catalog.return_value = [SimpleNamespace(id="email-type", name="draft_email")]
    set_full_context_fixture(tenant_id="qa", user_id="writer", bearer_token=None)
    file = {
        "file_id": "b977d8c2-720e-4dd3-bc87-01307a5a848b",
        "name": "Evidence.pdf",
        "content_type": "application/pdf",
        "size": 3,
    }
    export = AsyncMock(return_value=file)
    monkeypatch.setattr("agentflow_core.attachments.artifact_export.materialize_artifact_attachment", export)
    monkeypatch.setattr(
        "agentflow_core.artifacts.authored_content.search_attachment_files",
        AsyncMock(
            return_value=[
                {"file_id": file["file_id"], "original_name": file["name"], "file_size": 3, "file_type": ".pdf"}
            ]
        ),
    )
    content = {**current.content, "attachments": [{"art_id": "art_evidence", "format": "pdf"}]}
    if stale:
        storage.save.side_effect = ArtifactContentConflict("Artifact content changed.")
        emitted = []
        with pytest.raises(ToolError) as error:
            async for event in update_artifact(current.id, "0" * 64, content, runtime=runtime):
                emitted.append(event)
        assert error.value.error_type == "ArtifactContentChanged"
        assert emitted == []
        export.assert_not_awaited()
        storage.save.assert_not_awaited()
        return
    result = [
        event
        async for event in update_artifact(current.id, canonical_json_hash(current.content), content, runtime=runtime)
    ]
    from agentflow_core.artifacts.specs import normalize_artifact_content

    persisted = storage.save.await_args.args[1]
    assert normalize_artifact_content("draft_email", persisted)["attachments"] == [{**file, "type": ".pdf"}]
    export.assert_awaited_once_with(
        artifact_id="art_evidence", fmt="pdf", conversation_id=current.conversation_id, tenant="qa"
    )
    assert result[-1]["saved"] is True
    assert result[-1]["artifact_ids"] == [current.id]


@pytest.mark.parametrize(
    "patch",
    [
        {"format": "text", "operations": [{"path": "/content", "old_text": "café", "new_text": "東京"}]},
        {
            "format": "json_patch",
            "operations": [{"op": "replace", "path": "/content", "value": "Unchanged evidence — 東京"}],
        },
    ],
)
async def test_targeted_edit_through_registered_tool_saves_one_candidate_and_same_id(revision, patch):
    from agentflow_core.models.executable import EventType

    current, storage, runtime = revision
    events = [
        event
        async for event in update_artifact.get().run(
            {
                "artifact_id": current.id,
                "expected_content_hash": canonical_json_hash(current.content),
                "patch": patch,
            },
            runtime=runtime,
        )
    ]
    assert not [event for event in events if event.type == EventType.ERROR]
    assert storage.save.await_count == 1
    assert storage.save.await_args.args[0] == current.id
    assert storage.save.await_args.args[1] == {"title": "Original", "content": "Unchanged evidence — 東京"}
    assert current.content == {"title": "Original", "content": "Unchanged evidence — café"}


async def test_failed_batch_through_registered_tool_cannot_save_partial_candidate(revision):
    from agentflow_core.models.executable import EventType

    current, storage, runtime = revision
    events = [
        event
        async for event in update_artifact.get().run(
            {
                "artifact_id": current.id,
                "expected_content_hash": canonical_json_hash(current.content),
                "patch": {
                    "format": "text",
                    "operations": [
                        {"path": "/title", "old_text": "Original", "new_text": "Candidate"},
                        {"path": "/content", "old_text": "absent", "new_text": "Changed"},
                    ],
                },
            },
            runtime=runtime,
        )
    ]
    error = next(event for event in events if event.type == EventType.ERROR)
    assert error.content["error_type"] == "ArtifactEditInvalid"
    storage.save.assert_not_awaited()
    assert current.content["title"] == "Original"


async def test_tool_validation_outage_is_retryable_and_preserves_saved_draft(revision, monkeypatch):
    import agentflow_core.bundled.tools.internal.update_artifact as module
    from agentflow_core.tools.draft import ToolDraftValidationUnavailableError

    current, storage, runtime = revision
    monkeypatch.setattr(
        module.AuthoredArtifactContent,
        "prepare",
        AsyncMock(
            side_effect=(
                ToolDraftValidationUnavailableError(
                    "The tool validation service is unavailable. Please try again later."
                )
            )
        ),
    )
    with pytest.raises(ToolError) as error:
        _ = [
            event
            async for event in update_artifact(
                current.id, canonical_json_hash(current.content), current.content, runtime=runtime
            )
        ]
    assert error.value.error_type == "ArtifactValidationUnavailable"
    assert error.value.is_retryable is True
    storage.save.assert_not_awaited()
