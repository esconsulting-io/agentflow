from __future__ import annotations

from datetime import datetime, timezone
from unittest.mock import AsyncMock

from fastapi import HTTPException
import pytest

from app.endpoints import _artifact_crm_drafts as crm_drafts, _artifact_tool_actions as tool_actions
from app.middleware.auth0_middleware import AuthenticatedPrincipal
from framework.artifacts.tool_action_execution import (
    ArtifactToolActionClaim,
    ArtifactToolActionCompletion,
    ArtifactToolActionConflictError,
    ArtifactToolActionContentChangedError,
    ArtifactToolExecutionError,
    ArtifactToolInputValidationError,
    ArtifactToolUnavailableError,
)
from framework.database.base import ArtifactData
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id

pytestmark = [pytest.mark.unit, pytest.mark.mock_only]


def _test_user() -> AuthenticatedPrincipal:
    return authenticated_principal_fixture(
        user_id=canonical_test_user_id("auth0|crm-reviewer"),
        email="reviewer@example.com",
        tenant_name="tenant-a",
        name="CRM Reviewer",
    )


def _artifact(
    *,
    artifact_type: str = "crm_change",
    content: dict | None = None,
    state: dict | None = None,
) -> ArtifactData:
    now = datetime.now(timezone.utc)
    return ArtifactData(
        id="art_crm_1",
        conversation_id="conv_1",
        artifact_type=artifact_type,
        content=content
        or {
            "operation": "update",
            "object_type": "accounts",
            "record_id": "acct-1",
            "record_name": "Acme",
            "changes": [
                {
                    "field": "renewalDate",
                    "field_id": "field-renewal-date",
                    "label": "Renewal date",
                    "field_type": "date",
                    "options": None,
                    "old_value": None,
                    "new_value": "2026-07-31",
                }
            ],
        },
        state=state or {},
        created_at=now,
        updated_at=now,
    )


def _review_body(artifact: ArtifactData) -> crm_drafts.CrmChangeApplyRequest | crm_drafts.CustomFieldCreateRequest:
    request_type = (
        crm_drafts.CustomFieldCreateRequest
        if artifact.artifact_type == "draft_custom_field"
        else crm_drafts.CrmChangeApplyRequest
    )
    return request_type(expected_content=artifact.content)


def _require_artifact(artifact: ArtifactData):
    async def _require(artifact_id: str) -> ArtifactData:
        assert artifact_id == artifact.id
        return artifact

    return _require


def _patch_request_services(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tool_actions, "require_conversation_access", AsyncMock())
    monkeypatch.setattr(crm_drafts, "set_request_tool_context", AsyncMock())
    monkeypatch.setattr(tool_actions, "release_artifact_tool_action_claim", AsyncMock())
    monkeypatch.setattr(tool_actions, "mark_artifact_tool_action_outcome_unknown", AsyncMock())


@pytest.mark.asyncio
async def test_apply_crm_change_runs_declared_tools_and_persists_terminal_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    artifact = _artifact()
    _patch_request_services(monkeypatch)
    claim = AsyncMock(return_value=ArtifactToolActionClaim(artifact=artifact, already_completed=False))
    monkeypatch.setattr(
        crm_drafts,
        "claim_artifact_tool_action",
        claim,
    )
    preflight_tool = AsyncMock(
        return_value={
            "object_type": "accounts",
            "record": {
                "id": "acct-1",
                "name": "Acme",
                "renewal_date": None,
            },
        }
    )
    mutation_tool = AsyncMock(
        return_value={
            "success": True,
            "object_type": "accounts",
            "record_id": "acct-1",
            "writeback": {
                "status": "pending",
                "target_crms": ["salesforce"],
                "ids": ["outbox-1"],
            },
        }
    )
    monkeypatch.setattr(crm_drafts, "execute_artifact_tool", preflight_tool)
    monkeypatch.setattr(tool_actions, "execute_artifact_tool_mutation", mutation_tool)
    action_event = {"part_id": "ctx_action_art_crm_1_applied"}
    complete = AsyncMock(
        return_value=ArtifactToolActionCompletion(
            artifact=artifact,
            action_events=(action_event,),
        )
    )
    monkeypatch.setattr(crm_drafts, "complete_artifact_tool_action", complete)
    queue_goal_progress = AsyncMock()
    monkeypatch.setattr(
        crm_drafts,
        "queue_goal_progress_for_artifact_state_actions",
        queue_goal_progress,
    )

    response = await crm_drafts.apply_crm_change(
        artifact_id=artifact.id,
        body=_review_body(artifact),
        current_user=_test_user(),
        credentials=None,
        require_artifact=_require_artifact(artifact),
    )

    assert response.record_id == "acct-1"
    assert claim.await_args.kwargs["expected_content"]["changes"][0] == {
        "field": "renewalDate",
        "field_id": "field-renewal-date",
        "label": "Renewal date",
        "field_type": "date",
        "options": None,
        "old_value": None,
        "new_value": "2026-07-31",
    }
    assert preflight_tool.await_args.kwargs["tool_name"] == "get_record"
    assert mutation_tool.await_args.kwargs["tool_name"] == "update_record"
    assert mutation_tool.await_args.kwargs["arguments"] == {
        "object_type": "accounts",
        "record_id": "acct-1",
        "fields": {"renewalDate": "2026-07-31"},
    }
    assert complete.await_args.kwargs["tool_name"] == "update_record"
    assert complete.await_args.kwargs["result_state"] == {
        "applied_record_id": "acct-1",
        "writeback_status": "pending",
        "writeback_target_crms": ["salesforce"],
    }
    queue_goal_progress.assert_awaited_once_with(
        conversation_id="conv_1",
        action_events=(action_event,),
        current_user=_test_user(),
        credentials=None,
        source="apply_crm_change",
    )


@pytest.mark.asyncio
async def test_apply_crm_change_is_idempotent_after_terminal_state(monkeypatch: pytest.MonkeyPatch) -> None:
    artifact = _artifact(state={"applied": True, "applied_record_id": "acct-1"})
    _patch_request_services(monkeypatch)
    monkeypatch.setattr(
        crm_drafts,
        "claim_artifact_tool_action",
        AsyncMock(return_value=ArtifactToolActionClaim(artifact=artifact, already_completed=True)),
    )
    execute_tool = AsyncMock()
    monkeypatch.setattr(crm_drafts, "execute_artifact_tool", execute_tool)

    response = await crm_drafts.apply_crm_change(
        artifact_id=artifact.id,
        body=_review_body(artifact),
        current_user=_test_user(),
        credentials=None,
        require_artifact=_require_artifact(artifact),
    )

    assert response.already_applied is True
    execute_tool.assert_not_awaited()


@pytest.mark.asyncio
async def test_create_custom_field_runs_declared_tool(monkeypatch: pytest.MonkeyPatch) -> None:
    artifact = _artifact(
        artifact_type="draft_custom_field",
        content={
            "object_type": "accounts",
            "label": "Renewal tier",
            "field_type": "picklist",
            "field_kind": "custom",
            "description": "Renewal priority",
            "options": ["High", "Standard"],
        },
    )
    _patch_request_services(monkeypatch)
    monkeypatch.setattr(
        crm_drafts,
        "claim_artifact_tool_action",
        AsyncMock(return_value=ArtifactToolActionClaim(artifact=artifact, already_completed=False)),
    )
    field = {
        "id": "field-1",
        "name": "renewalTier",
        "label": "Renewal tier",
        "type": "array",
        "object_type": "accounts",
        "options": ["High", "Standard"],
        "snowflake_column_name": "renewal_tier",
        "snowflake_synced": False,
    }
    execute_tool = AsyncMock(return_value={"success": True, "field": field})
    monkeypatch.setattr(tool_actions, "execute_artifact_tool_mutation", execute_tool)
    complete = AsyncMock(return_value=ArtifactToolActionCompletion(artifact=artifact, action_events=()))
    monkeypatch.setattr(crm_drafts, "complete_artifact_tool_action", complete)

    response = await crm_drafts.create_custom_field_from_draft(
        artifact_id=artifact.id,
        body=_review_body(artifact),
        current_user=_test_user(),
        credentials=None,
        require_artifact=_require_artifact(artifact),
    )

    assert response.field.model_dump() == {
        "id": "field-1",
        "name": "renewalTier",
        "label": "Renewal tier",
        "type": "array",
        "object_type": "accounts",
        "options": ["High", "Standard"],
        "snowflake_column_name": "renewal_tier",
        "snowflake_synced": False,
    }
    assert execute_tool.await_args.kwargs["tool_name"] == "create_custom_field"
    assert complete.await_args.kwargs["result_state"]["created_field_id"] == "field-1"
    assert complete.await_args.kwargs["result_state"]["created_field"] == field


@pytest.mark.asyncio
async def test_create_custom_field_replay_returns_the_persisted_exact_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    field = {
        "id": "field-1",
        "name": "renewalTier",
        "label": "Renewal tier",
        "type": "array",
        "object_type": "accounts",
        "options": ["High", "Standard"],
        "snowflake_column_name": "renewal_tier",
        "snowflake_synced": False,
    }
    artifact = _artifact(
        artifact_type="draft_custom_field",
        content={
            "object_type": "accounts",
            "label": "Renewal tier",
            "field_type": "picklist",
            "field_kind": "custom",
            "description": "Renewal priority",
            "options": ["High", "Standard"],
        },
        state={
            "created": True,
            "created_field_id": "field-1",
            "created_field": field,
        },
    )
    _patch_request_services(monkeypatch)
    monkeypatch.setattr(
        crm_drafts,
        "claim_artifact_tool_action",
        AsyncMock(return_value=ArtifactToolActionClaim(artifact=artifact, already_completed=True)),
    )
    execute_tool = AsyncMock()
    monkeypatch.setattr(tool_actions, "execute_artifact_tool_mutation", execute_tool)

    response = await crm_drafts.create_custom_field_from_draft(
        artifact_id=artifact.id,
        body=_review_body(artifact),
        current_user=_test_user(),
        credentials=None,
        require_artifact=_require_artifact(artifact),
    )

    assert response.already_created is True
    assert response.field.model_dump(mode="json") == field
    execute_tool.assert_not_awaited()


@pytest.mark.asyncio
async def test_known_tool_validation_error_releases_claim(monkeypatch: pytest.MonkeyPatch) -> None:
    artifact = _artifact()
    _patch_request_services(monkeypatch)
    monkeypatch.setattr(
        crm_drafts,
        "claim_artifact_tool_action",
        AsyncMock(return_value=ArtifactToolActionClaim(artifact=artifact, already_completed=False)),
    )
    monkeypatch.setattr(
        crm_drafts,
        "execute_artifact_tool",
        AsyncMock(
            return_value={
                "object_type": "accounts",
                "record": {"id": "acct-1", "name": "Acme", "renewal_date": None},
            }
        ),
    )
    monkeypatch.setattr(
        tool_actions,
        "execute_artifact_tool",
        AsyncMock(side_effect=ArtifactToolInputValidationError("Invalid field", error_type="ToolValidationError")),
    )

    with pytest.raises(HTTPException) as exc_info:
        await crm_drafts.apply_crm_change(
            artifact_id=artifact.id,
            body=_review_body(artifact),
            current_user=_test_user(),
            credentials=None,
            require_artifact=_require_artifact(artifact),
        )

    assert exc_info.value.status_code == 400
    tool_actions.release_artifact_tool_action_claim.assert_awaited_once()
    tool_actions.mark_artifact_tool_action_outcome_unknown.assert_not_awaited()


@pytest.mark.asyncio
async def test_ambiguous_write_error_marks_outcome_unknown(monkeypatch: pytest.MonkeyPatch) -> None:
    artifact = _artifact()
    _patch_request_services(monkeypatch)
    monkeypatch.setattr(
        crm_drafts,
        "claim_artifact_tool_action",
        AsyncMock(return_value=ArtifactToolActionClaim(artifact=artifact, already_completed=False)),
    )
    monkeypatch.setattr(
        crm_drafts,
        "execute_artifact_tool",
        AsyncMock(
            return_value={
                "object_type": "accounts",
                "record": {"id": "acct-1", "name": "Acme", "renewal_date": None},
            }
        ),
    )
    monkeypatch.setattr(
        tool_actions,
        "execute_artifact_tool",
        AsyncMock(side_effect=ArtifactToolExecutionError("Timed out", error_type="TIMEOUT")),
    )

    with pytest.raises(HTTPException) as exc_info:
        await crm_drafts.apply_crm_change(
            artifact_id=artifact.id,
            body=_review_body(artifact),
            current_user=_test_user(),
            credentials=None,
            require_artifact=_require_artifact(artifact),
        )

    assert exc_info.value.status_code == 502
    tool_actions.mark_artifact_tool_action_outcome_unknown.assert_awaited_once()


@pytest.mark.asyncio
async def test_prewrite_lifecycle_conflict_does_not_mark_outcome_unknown(monkeypatch: pytest.MonkeyPatch) -> None:
    artifact = _artifact()
    config = tool_actions.require_artifact_tool_action_config("crm_change", "apply")
    execute_tool = AsyncMock(side_effect=ArtifactToolActionConflictError("The action lease changed."))
    mark_unknown = AsyncMock()
    release_claim = AsyncMock()
    monkeypatch.setattr(tool_actions, "execute_artifact_tool", execute_tool)
    monkeypatch.setattr(tool_actions, "try_mark_artifact_tool_action_outcome_unknown", mark_unknown)
    monkeypatch.setattr(tool_actions, "try_release_artifact_tool_action_claim", release_claim)

    with pytest.raises(HTTPException) as exc_info:
        await tool_actions.execute_artifact_tool_mutation(
            artifact=artifact,
            config=config,
            tool_name="update_record",
            arguments={
                "object_type": "accounts",
                "record_id": "acct-1",
                "fields": {"renewalDate": "2026-07-31"},
            },
            tenant_id="tenant-a",
            user_id=_test_user().user_id,
        )

    assert exc_info.value.status_code == 409
    mark_unknown.assert_not_awaited()
    release_claim.assert_not_awaited()


@pytest.mark.asyncio
async def test_unavailable_write_tool_releases_claim(monkeypatch: pytest.MonkeyPatch) -> None:
    artifact = _artifact()
    _patch_request_services(monkeypatch)
    monkeypatch.setattr(
        crm_drafts,
        "claim_artifact_tool_action",
        AsyncMock(return_value=ArtifactToolActionClaim(artifact=artifact, already_completed=False)),
    )
    monkeypatch.setattr(
        crm_drafts,
        "execute_artifact_tool",
        AsyncMock(
            return_value={
                "object_type": "accounts",
                "record": {"id": "acct-1", "name": "Acme", "renewal_date": None},
            }
        ),
    )
    monkeypatch.setattr(
        tool_actions,
        "execute_artifact_tool",
        AsyncMock(side_effect=ArtifactToolUnavailableError("update_record is disabled")),
    )

    with pytest.raises(HTTPException) as exc_info:
        await crm_drafts.apply_crm_change(
            artifact_id=artifact.id,
            body=_review_body(artifact),
            current_user=_test_user(),
            credentials=None,
            require_artifact=_require_artifact(artifact),
        )

    assert exc_info.value.status_code == 409
    tool_actions.release_artifact_tool_action_claim.assert_awaited_once()
    tool_actions.mark_artifact_tool_action_outcome_unknown.assert_not_awaited()


@pytest.mark.asyncio
async def test_invalid_post_write_result_marks_outcome_unknown(monkeypatch: pytest.MonkeyPatch) -> None:
    artifact = _artifact()
    _patch_request_services(monkeypatch)
    monkeypatch.setattr(
        crm_drafts,
        "claim_artifact_tool_action",
        AsyncMock(return_value=ArtifactToolActionClaim(artifact=artifact, already_completed=False)),
    )
    monkeypatch.setattr(
        crm_drafts,
        "execute_artifact_tool",
        AsyncMock(
            return_value={
                "object_type": "accounts",
                "record": {"id": "acct-1", "name": "Acme", "renewal_date": None},
            }
        ),
    )
    monkeypatch.setattr(
        tool_actions,
        "execute_artifact_tool_mutation",
        AsyncMock(return_value={"success": True}),
    )

    with pytest.raises(HTTPException) as exc_info:
        await crm_drafts.apply_crm_change(
            artifact_id=artifact.id,
            body=_review_body(artifact),
            current_user=_test_user(),
            credentials=None,
            require_artifact=_require_artifact(artifact),
        )

    assert exc_info.value.status_code == 502
    tool_actions.mark_artifact_tool_action_outcome_unknown.assert_awaited_once()


@pytest.mark.asyncio
async def test_stale_reviewed_content_returns_conflict(monkeypatch: pytest.MonkeyPatch) -> None:
    artifact = _artifact()
    _patch_request_services(monkeypatch)
    monkeypatch.setattr(
        crm_drafts,
        "claim_artifact_tool_action",
        AsyncMock(side_effect=ArtifactToolActionContentChangedError("Review latest content.")),
    )

    with pytest.raises(HTTPException) as exc_info:
        await crm_drafts.apply_crm_change(
            artifact_id=artifact.id,
            body=_review_body(artifact),
            current_user=_test_user(),
            credentials=None,
            require_artifact=_require_artifact(artifact),
        )

    assert exc_info.value.status_code == 409


@pytest.mark.asyncio
async def test_discard_rejects_action_in_progress(monkeypatch: pytest.MonkeyPatch) -> None:
    artifact = _artifact()
    _patch_request_services(monkeypatch)
    monkeypatch.setattr(
        tool_actions,
        "discard_artifact_tool_action",
        AsyncMock(side_effect=ArtifactToolActionConflictError("Already in progress.")),
    )

    with pytest.raises(HTTPException) as exc_info:
        await tool_actions.discard_reviewed_artifact(
            artifact_id=artifact.id,
            body=tool_actions.ArtifactReviewDiscardRequest(
                expected_content=artifact.content,
            ),
            current_user=_test_user(),
            credentials=None,
            require_artifact=_require_artifact(artifact),
        )

    assert exc_info.value.status_code == 409


@pytest.mark.asyncio
async def test_discard_returns_canonical_artifact_and_queues_action_event(monkeypatch: pytest.MonkeyPatch) -> None:
    artifact = _artifact()
    discarded = _artifact(state={"discarded": True, "discarded_at": "2026-07-16T12:00:00+00:00"})
    action_event = {"part_id": "ctx_action_art_crm_1_discarded"}
    _patch_request_services(monkeypatch)
    monkeypatch.setattr(
        tool_actions,
        "discard_artifact_tool_action",
        AsyncMock(
            return_value=ArtifactToolActionCompletion(
                artifact=discarded,
                action_events=(action_event,),
            )
        ),
    )
    queue_goal_progress = AsyncMock()
    monkeypatch.setattr(
        tool_actions,
        "queue_goal_progress_for_artifact_state_actions",
        queue_goal_progress,
    )

    response = await tool_actions.discard_reviewed_artifact(
        artifact_id=artifact.id,
        body=tool_actions.ArtifactReviewDiscardRequest(
            expected_content=artifact.content,
        ),
        current_user=_test_user(),
        credentials=None,
        require_artifact=_require_artifact(artifact),
    )

    assert response.artifact.state["discarded"] is True
    assert tool_actions.discard_artifact_tool_action.await_args.kwargs["config"].action_name == "apply"
    queue_goal_progress.assert_awaited_once_with(
        conversation_id="conv_1",
        action_events=(action_event,),
        current_user=_test_user(),
        credentials=None,
        source="discard_reviewed_artifact",
    )


@pytest.mark.asyncio
async def test_crm_action_rejects_wrong_artifact_type(monkeypatch: pytest.MonkeyPatch) -> None:
    artifact = _artifact(artifact_type="draft_custom_field")
    monkeypatch.setattr(tool_actions, "require_conversation_access", AsyncMock())

    with pytest.raises(HTTPException) as exc_info:
        await crm_drafts.apply_crm_change(
            artifact_id=artifact.id,
            body=crm_drafts.CrmChangeApplyRequest(expected_content=artifact.content),
            current_user=_test_user(),
            credentials=None,
            require_artifact=_require_artifact(artifact),
        )

    assert exc_info.value.status_code == 400
