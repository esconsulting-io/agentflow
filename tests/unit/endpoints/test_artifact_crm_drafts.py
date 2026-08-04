from __future__ import annotations

import asyncio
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


def _review_body(
    artifact: ArtifactData,
) -> crm_drafts.CrmBatchChangeApplyRequest | crm_drafts.CrmChangeApplyRequest | crm_drafts.CustomFieldCreateRequest:
    request_type = {
        "crm_batch_change": crm_drafts.CrmBatchChangeApplyRequest,
        "draft_custom_field": crm_drafts.CustomFieldCreateRequest,
    }.get(artifact.artifact_type, crm_drafts.CrmChangeApplyRequest)
    return request_type(expected_content=artifact.content)


def _batch_artifact(*, state: dict | None = None) -> ArtifactData:
    return _artifact(
        artifact_type="crm_batch_change",
        content={
            "operation": "update",
            "object_type": "accounts",
            "records": [
                {
                    "record_id": "acct-1",
                    "record_name": "Acme",
                    "changes": [
                        {
                            "field": "renewalRisk",
                            "field_id": "field-risk",
                            "label": "Renewal risk",
                            "field_type": "picklist",
                            "options": [
                                {"value": "low", "label": "Low"},
                                {"value": "high", "label": "High"},
                            ],
                            "old_value": "high",
                            "new_value": "low",
                        }
                    ],
                },
                {
                    "record_id": "acct-2",
                    "record_name": "Beta",
                    "changes": [
                        {
                            "field": "renewalRisk",
                            "field_id": "field-risk",
                            "label": "Renewal risk",
                            "field_type": "picklist",
                            "options": [
                                {"value": "low", "label": "Low"},
                                {"value": "high", "label": "High"},
                            ],
                            "old_value": "high",
                            "new_value": "low",
                        }
                    ],
                },
            ],
        },
        state=state,
    )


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


def _record_snapshot(record_id: str, record_name: str, field_values_by_id: dict) -> dict:
    return {
        "object_type": "accounts",
        "record": {"id": record_id, "name": record_name, "field_values_by_id": field_values_by_id},
    }


def _write_result(
    *,
    status: str = "completed",
    outcome_unknown: bool = False,
    error: str | None = None,
    search_index_success: bool = True,
    crm_writeback_partial: bool | None = None,
) -> dict:
    return {
        "success": status in {"completed", "skipped"} and search_index_success,
        "syncly_persisted": True,
        "outcome_unknown": outcome_unknown,
        "object_type": "accounts",
        "record_id": "acct-1",
        "writeback": {
            "status": status,
            "target_crms": ["salesforce"],
            "ids": [],
            "error": error,
        },
        "search_index_success": search_index_success,
        "crm_writeback_partial": crm_writeback_partial,
        "record": None,
    }


def _batch_summary(*, succeeded: int, with_issues: int = 0, failed: int = 0, outcome_unknown: int = 0) -> dict:
    return {
        "requested": succeeded + with_issues + failed + outcome_unknown,
        "succeeded": succeeded,
        "with_issues": with_issues,
        "failed": failed,
        "outcome_unknown": outcome_unknown,
    }


def _batch_row(
    index: int,
    record_id: str,
    record_name: str,
    *,
    ok: bool = True,
    syncly_persisted: bool | None = True,
    outcome_unknown: bool = False,
    error: str | None = None,
    fields: dict | None = None,
    search_index_success: bool | None = True,
    crm_writeback_partial: bool | None = None,
) -> dict:
    return {
        "index": index,
        "ok": ok,
        "syncly_persisted": syncly_persisted,
        "outcome_unknown": outcome_unknown,
        "id": record_id,
        "name": record_name,
        "error": error,
        "fields": {"renewalRisk": "low"} if fields is None else fields,
        "search_index_success": search_index_success,
        "crm_writeback_partial": crm_writeback_partial,
    }


@pytest.mark.asyncio
async def test_apply_crm_change_uses_exact_field_id_snapshot_and_persists_terminal_state(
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
    snapshot = _record_snapshot("acct-1", "Acme", {"field-renewal-date": None})
    snapshot["record"]["field_values"] = {"renewalDate": "ambiguous-name-value"}
    preflight_tool = AsyncMock(return_value=snapshot)
    mutation_tool = AsyncMock(return_value=_write_result())
    monkeypatch.setattr(crm_drafts, "execute_artifact_tool", preflight_tool)
    monkeypatch.setattr(tool_actions, "execute_artifact_tool_mutation", mutation_tool)
    action_event = {"part_id": "ctx_action_art_crm_1_applied"}
    complete = AsyncMock(
        return_value=ArtifactToolActionCompletion(
            artifact=artifact,
            action_events=(action_event,),
            resolved_review_marker_id="cm_review_1",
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
    assert response.resolved_review_marker_id == "cm_review_1"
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
        "writeback_status": "completed",
        "writeback_target_crms": ["salesforce"],
        "writeback_error": None,
        "search_index_success": True,
        "crm_writeback_partial": None,
    }
    queue_goal_progress.assert_awaited_once_with(
        conversation_id="conv_1",
        action_events=(action_event,),
        current_user=_test_user(),
        credentials=None,
        source="apply_crm_change",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("writeback_status", "outcome_unknown"),
    [("failed", False), ("unknown", True)],
)
async def test_apply_crm_change_preserves_downstream_issue_truth(
    monkeypatch: pytest.MonkeyPatch,
    writeback_status: str,
    outcome_unknown: bool,
) -> None:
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
        AsyncMock(return_value=_record_snapshot("acct-1", "Acme", {"field-renewal-date": None})),
    )
    monkeypatch.setattr(
        tool_actions,
        "execute_artifact_tool_mutation",
        AsyncMock(
            return_value=_write_result(
                status=writeback_status,
                outcome_unknown=outcome_unknown,
                error="Salesforce write was not confirmed",
                crm_writeback_partial=False if writeback_status == "failed" else None,
            )
        ),
    )
    complete = AsyncMock(return_value=ArtifactToolActionCompletion(artifact=artifact, action_events=()))
    mark_unknown = AsyncMock(return_value=artifact)
    monkeypatch.setattr(crm_drafts, "complete_artifact_tool_action", complete)
    monkeypatch.setattr(crm_drafts, "mark_artifact_tool_action_outcome_unknown", mark_unknown)
    monkeypatch.setattr(
        crm_drafts,
        "queue_goal_progress_for_artifact_state_actions",
        AsyncMock(),
    )

    response = await crm_drafts.apply_crm_change(
        artifact_id=artifact.id,
        body=_review_body(artifact),
        current_user=_test_user(),
        credentials=None,
        require_artifact=_require_artifact(artifact),
    )

    assert response.record_id == "acct-1"
    expected_state = {
        "applied_record_id": "acct-1",
        "writeback_status": writeback_status,
        "writeback_target_crms": ["salesforce"],
        "writeback_error": "Salesforce write was not confirmed",
        "search_index_success": True,
        "crm_writeback_partial": False if writeback_status == "failed" else None,
    }
    if outcome_unknown:
        mark_unknown.assert_awaited_once_with(
            artifact.id,
            config=crm_drafts.tool_actions.require_artifact_tool_action_config("crm_change", "apply"),
            tool_name="update_record",
            expected_content=artifact.content,
            result_state=expected_state,
        )
        complete.assert_not_awaited()
    else:
        assert complete.await_args.kwargs["result_state"] == expected_state
        mark_unknown.assert_not_awaited()


@pytest.mark.asyncio
async def test_apply_crm_change_rejects_missing_non_null_snapshot_value(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    artifact = _artifact()
    artifact.content["changes"][0]["old_value"] = "2026-07-01"
    _patch_request_services(monkeypatch)
    monkeypatch.setattr(
        crm_drafts,
        "claim_artifact_tool_action",
        AsyncMock(return_value=ArtifactToolActionClaim(artifact=artifact, already_completed=False)),
    )
    monkeypatch.setattr(
        crm_drafts,
        "execute_artifact_tool",
        AsyncMock(return_value=_record_snapshot("acct-1", "Acme", {})),
    )
    mutation_tool = AsyncMock()
    monkeypatch.setattr(tool_actions, "execute_artifact_tool_mutation", mutation_tool)

    with pytest.raises(HTTPException) as exc_info:
        await crm_drafts.apply_crm_change(
            artifact_id=artifact.id,
            body=_review_body(artifact),
            current_user=_test_user(),
            credentials=None,
            require_artifact=_require_artifact(artifact),
        )

    assert exc_info.value.status_code == 409
    assert "could not be verified" in str(exc_info.value.detail)
    mutation_tool.assert_not_awaited()


@pytest.mark.asyncio
async def test_apply_crm_change_rejects_missing_exact_field_id_values_contract(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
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
        AsyncMock(return_value={"object_type": "accounts", "record": {"id": "acct-1", "name": "Acme"}}),
    )
    mutation_tool = AsyncMock()
    monkeypatch.setattr(tool_actions, "execute_artifact_tool_mutation", mutation_tool)

    with pytest.raises(HTTPException) as exc_info:
        await crm_drafts.apply_crm_change(
            artifact_id=artifact.id,
            body=_review_body(artifact),
            current_user=_test_user(),
            credentials=None,
            require_artifact=_require_artifact(artifact),
        )

    assert exc_info.value.status_code == 502
    assert exc_info.value.detail == "get_record returned an invalid field_values_by_id result."
    mutation_tool.assert_not_awaited()


@pytest.mark.asyncio
async def test_apply_crm_change_rejects_record_name_case_drift(monkeypatch: pytest.MonkeyPatch) -> None:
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
        AsyncMock(return_value=_record_snapshot("acct-1", "ACME", {"field-renewal-date": None})),
    )
    mutation_tool = AsyncMock()
    monkeypatch.setattr(tool_actions, "execute_artifact_tool_mutation", mutation_tool)

    with pytest.raises(HTTPException) as exc_info:
        await crm_drafts.apply_crm_change(
            artifact_id=artifact.id,
            body=_review_body(artifact),
            current_user=_test_user(),
            credentials=None,
            require_artifact=_require_artifact(artifact),
        )

    assert exc_info.value.status_code == 409
    assert exc_info.value.detail == "The record name changed. Review a fresh CRM change before continuing."
    mutation_tool.assert_not_awaited()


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
async def test_apply_crm_batch_change_verifies_records_and_persists_exact_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    artifact = _batch_artifact()
    _patch_request_services(monkeypatch)
    monkeypatch.setattr(
        crm_drafts,
        "claim_artifact_tool_action",
        AsyncMock(return_value=ArtifactToolActionClaim(artifact=artifact, already_completed=False)),
    )
    preflight_tool = AsyncMock(
        side_effect=[
            _record_snapshot("acct-1", "Acme", {"field-risk": "high"}),
            _record_snapshot("acct-2", "Beta", {"field-risk": "high"}),
        ]
    )
    monkeypatch.setattr(crm_drafts, "execute_artifact_tool", preflight_tool)
    batch_result = {
        "success": False,
        "operation": "update",
        "object_type": "accounts",
        "summary": _batch_summary(succeeded=1, with_issues=1),
        "results": [
            _batch_row(0, "acct-1", "Acme"),
            _batch_row(
                1,
                "acct-2",
                "Beta",
                ok=False,
                error="Denied",
                crm_writeback_partial=False,
            ),
        ],
    }
    mutation_tool = AsyncMock(return_value=batch_result)
    monkeypatch.setattr(tool_actions, "execute_artifact_tool_mutation", mutation_tool)
    action_event = {"part_id": "ctx_action_art_crm_1_applied"}
    complete = AsyncMock(
        return_value=ArtifactToolActionCompletion(
            artifact=artifact,
            action_events=(action_event,),
            resolved_review_marker_id="cm_review_1",
        )
    )
    monkeypatch.setattr(crm_drafts, "complete_artifact_tool_action", complete)
    queue_goal_progress = AsyncMock()
    monkeypatch.setattr(
        crm_drafts,
        "queue_goal_progress_for_artifact_state_actions",
        queue_goal_progress,
    )

    response = await crm_drafts.apply_crm_batch_change(
        artifact_id=artifact.id,
        body=_review_body(artifact),
        current_user=_test_user(),
        credentials=None,
        require_artifact=_require_artifact(artifact),
    )

    assert response.batch_result.summary.model_dump() == {
        "requested": 2,
        "succeeded": 1,
        "with_issues": 1,
        "failed": 0,
        "outcome_unknown": 0,
    }
    assert response.resolved_review_marker_id == "cm_review_1"
    assert response.model_dump(mode="json", by_alias=True)["batchResult"]["results"][1]["error"] == "Denied"
    assert preflight_tool.await_count == 2
    assert all(call.kwargs["tool_name"] == "get_record" for call in preflight_tool.await_args_list)
    assert mutation_tool.await_args.kwargs == {
        "artifact": artifact,
        "config": tool_actions.require_artifact_tool_action_config("crm_batch_change", "apply"),
        "tool_name": "batch_update_records",
        "arguments": {
            "object_type": "accounts",
            "updates": [
                {
                    "record_id": "acct-1",
                    "record_name": "Acme",
                    "fields": {"renewalRisk": "low"},
                    "field_ids": {"renewalRisk": "field-risk"},
                    "field_types": {"renewalRisk": "picklist"},
                },
                {
                    "record_id": "acct-2",
                    "record_name": "Beta",
                    "fields": {"renewalRisk": "low"},
                    "field_ids": {"renewalRisk": "field-risk"},
                    "field_types": {"renewalRisk": "picklist"},
                },
            ],
        },
        "tenant_id": "tenant-a",
        "user_id": _test_user().user_id,
        "pre_mutation_error_types": frozenset({"PRE_MUTATION_INVALID_RESULT", "VALIDATION_ERROR"}),
    }
    assert complete.await_args.kwargs["result_state"] == {
        "batch_result": {
            "operation": "update",
            "object_type": "accounts",
            "summary": _batch_summary(succeeded=1, with_issues=1),
            "results": [
                _batch_row(0, "acct-1", "Acme"),
                _batch_row(
                    1,
                    "acct-2",
                    "Beta",
                    ok=False,
                    error="Denied",
                    crm_writeback_partial=False,
                ),
            ],
        }
    }
    queue_goal_progress.assert_awaited_once_with(
        conversation_id="conv_1",
        action_events=(action_event,),
        current_user=_test_user(),
        credentials=None,
        source="apply_crm_batch_change",
    )


@pytest.mark.asyncio
async def test_apply_crm_batch_change_persists_record_level_unknown_outcome(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    artifact = _batch_artifact()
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
            side_effect=[
                _record_snapshot("acct-1", "Acme", {"field-risk": "high"}),
                _record_snapshot("acct-2", "Beta", {"field-risk": "high"}),
            ]
        ),
    )
    result = {
        "success": False,
        "operation": "update",
        "object_type": "accounts",
        "summary": _batch_summary(succeeded=1, outcome_unknown=1),
        "results": [
            _batch_row(0, "acct-1", "Acme"),
            _batch_row(
                1,
                "acct-2",
                "Beta",
                ok=False,
                syncly_persisted=None,
                outcome_unknown=True,
                error="GraphQL transport failed",
                fields={},
                search_index_success=None,
            ),
        ],
    }
    monkeypatch.setattr(tool_actions, "execute_artifact_tool_mutation", AsyncMock(return_value=result))
    mark_unknown = AsyncMock(return_value=artifact)
    monkeypatch.setattr(crm_drafts, "mark_artifact_tool_action_outcome_unknown", mark_unknown)
    complete = AsyncMock()
    monkeypatch.setattr(crm_drafts, "complete_artifact_tool_action", complete)

    response = await crm_drafts.apply_crm_batch_change(
        artifact_id=artifact.id,
        body=_review_body(artifact),
        current_user=_test_user(),
        credentials=None,
        require_artifact=_require_artifact(artifact),
    )

    assert response.batch_result.summary.outcome_unknown == 1
    assert response.batch_result.results[1].outcome_unknown is True
    assert mark_unknown.await_args.kwargs["result_state"] == {
        "batch_result": response.batch_result.model_dump(mode="json")
    }
    complete.assert_not_awaited()


@pytest.mark.asyncio
async def test_apply_crm_batch_change_preserves_validated_result_when_completion_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    artifact = _batch_artifact()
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
            side_effect=[
                _record_snapshot("acct-1", "Acme", {"field-risk": "high"}),
                _record_snapshot("acct-2", "Beta", {"field-risk": "high"}),
            ]
        ),
    )
    validated_batch_result = {
        "operation": "update",
        "object_type": "accounts",
        "summary": _batch_summary(succeeded=2),
        "results": [
            _batch_row(0, "acct-1", "Acme"),
            _batch_row(1, "acct-2", "Beta"),
        ],
    }
    monkeypatch.setattr(
        tool_actions,
        "execute_artifact_tool_mutation",
        AsyncMock(return_value={"success": True, **validated_batch_result}),
    )
    monkeypatch.setattr(
        crm_drafts,
        "complete_artifact_tool_action",
        AsyncMock(side_effect=RuntimeError("database unavailable")),
    )

    with pytest.raises(HTTPException) as exc_info:
        await crm_drafts.apply_crm_batch_change(
            artifact_id=artifact.id,
            body=_review_body(artifact),
            current_user=_test_user(),
            credentials=None,
            require_artifact=_require_artifact(artifact),
        )

    assert exc_info.value.status_code == 500
    tool_actions.mark_artifact_tool_action_outcome_unknown.assert_awaited_once()
    assert tool_actions.mark_artifact_tool_action_outcome_unknown.await_args.args == (artifact.id,)
    assert tool_actions.mark_artifact_tool_action_outcome_unknown.await_args.kwargs["result_state"] == {
        "batch_result": validated_batch_result
    }


@pytest.mark.asyncio
async def test_apply_crm_batch_change_rejects_stale_record_before_mutation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    artifact = _batch_artifact()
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
            side_effect=[
                _record_snapshot("acct-1", "Acme", {"field-risk": "medium"}),
                _record_snapshot("acct-2", "Beta", {"field-risk": "high"}),
            ]
        ),
    )
    mutation_tool = AsyncMock()
    monkeypatch.setattr(tool_actions, "execute_artifact_tool_mutation", mutation_tool)

    with pytest.raises(HTTPException) as exc_info:
        await crm_drafts.apply_crm_batch_change(
            artifact_id=artifact.id,
            body=_review_body(artifact),
            current_user=_test_user(),
            credentials=None,
            require_artifact=_require_artifact(artifact),
        )

    assert exc_info.value.status_code == 409
    assert "Acme" in str(exc_info.value.detail)
    mutation_tool.assert_not_awaited()
    tool_actions.release_artifact_tool_action_claim.assert_awaited_once()


@pytest.mark.asyncio
async def test_apply_crm_batch_change_releases_claim_on_unexpected_preflight_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    artifact = _batch_artifact()
    _patch_request_services(monkeypatch)
    monkeypatch.setattr(
        crm_drafts,
        "claim_artifact_tool_action",
        AsyncMock(return_value=ArtifactToolActionClaim(artifact=artifact, already_completed=False)),
    )
    monkeypatch.setattr(
        crm_drafts,
        "execute_artifact_tool",
        AsyncMock(side_effect=RuntimeError("record lookup failed")),
    )
    mutation_tool = AsyncMock()
    monkeypatch.setattr(tool_actions, "execute_artifact_tool_mutation", mutation_tool)

    with pytest.raises(HTTPException) as exc_info:
        await crm_drafts.apply_crm_batch_change(
            artifact_id=artifact.id,
            body=_review_body(artifact),
            current_user=_test_user(),
            credentials=None,
            require_artifact=_require_artifact(artifact),
        )

    assert exc_info.value.status_code == 500
    mutation_tool.assert_not_awaited()
    tool_actions.release_artifact_tool_action_claim.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel_stage", ["request_context", "snapshot_preflight"])
async def test_apply_crm_batch_change_releases_claim_when_pre_mutation_work_is_cancelled(
    monkeypatch: pytest.MonkeyPatch,
    cancel_stage: str,
) -> None:
    artifact = _batch_artifact()
    _patch_request_services(monkeypatch)
    monkeypatch.setattr(
        crm_drafts,
        "claim_artifact_tool_action",
        AsyncMock(return_value=ArtifactToolActionClaim(artifact=artifact, already_completed=False)),
    )
    if cancel_stage == "request_context":
        monkeypatch.setattr(
            crm_drafts,
            "set_request_tool_context",
            AsyncMock(side_effect=asyncio.CancelledError()),
        )
    else:
        monkeypatch.setattr(
            crm_drafts,
            "execute_artifact_tool",
            AsyncMock(side_effect=asyncio.CancelledError()),
        )
    mutation_tool = AsyncMock()
    monkeypatch.setattr(tool_actions, "execute_artifact_tool_mutation", mutation_tool)

    with pytest.raises(asyncio.CancelledError):
        await crm_drafts.apply_crm_batch_change(
            artifact_id=artifact.id,
            body=_review_body(artifact),
            current_user=_test_user(),
            credentials=None,
            require_artifact=_require_artifact(artifact),
        )

    mutation_tool.assert_not_awaited()
    tool_actions.release_artifact_tool_action_claim.assert_awaited_once_with(
        artifact.id,
        config=tool_actions.require_artifact_tool_action_config("crm_batch_change", "apply"),
        expected_content=_review_body(artifact).expected_content.model_dump(mode="json"),
    )


@pytest.mark.asyncio
async def test_apply_crm_batch_change_replays_persisted_result_without_tools(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    persisted_result = {
        "operation": "update",
        "object_type": "accounts",
        "summary": _batch_summary(succeeded=2),
        "results": [
            _batch_row(0, "acct-1", "Acme"),
            _batch_row(1, "acct-2", "Beta"),
        ],
    }
    artifact = _batch_artifact(state={"applied": True, "batch_result": persisted_result})
    _patch_request_services(monkeypatch)
    monkeypatch.setattr(
        crm_drafts,
        "claim_artifact_tool_action",
        AsyncMock(return_value=ArtifactToolActionClaim(artifact=artifact, already_completed=True)),
    )
    execute_tool = AsyncMock()
    monkeypatch.setattr(crm_drafts, "execute_artifact_tool", execute_tool)

    response = await crm_drafts.apply_crm_batch_change(
        artifact_id=artifact.id,
        body=_review_body(artifact),
        current_user=_test_user(),
        credentials=None,
        require_artifact=_require_artifact(artifact),
    )

    assert response.already_applied is True
    assert response.batch_result.summary.succeeded == 2
    execute_tool.assert_not_awaited()


@pytest.mark.asyncio
async def test_apply_crm_batch_change_marks_unknown_when_write_result_identity_is_invalid(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    artifact = _batch_artifact()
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
            side_effect=[
                _record_snapshot("acct-1", "Acme", {"field-risk": "high"}),
                _record_snapshot("acct-2", "Beta", {"field-risk": "high"}),
            ]
        ),
    )
    monkeypatch.setattr(
        tool_actions,
        "execute_artifact_tool_mutation",
        AsyncMock(
            return_value={
                "success": True,
                "operation": "update",
                "object_type": "accounts",
                "summary": _batch_summary(succeeded=2),
                "results": [
                    _batch_row(0, "acct-2", "Beta"),
                    _batch_row(1, "acct-1", "Acme"),
                ],
            }
        ),
    )
    complete = AsyncMock()
    monkeypatch.setattr(crm_drafts, "complete_artifact_tool_action", complete)

    with pytest.raises(HTTPException) as exc_info:
        await crm_drafts.apply_crm_batch_change(
            artifact_id=artifact.id,
            body=_review_body(artifact),
            current_user=_test_user(),
            credentials=None,
            require_artifact=_require_artifact(artifact),
        )

    assert exc_info.value.status_code == 502
    tool_actions.mark_artifact_tool_action_outcome_unknown.assert_awaited_once()
    complete.assert_not_awaited()


@pytest.mark.asyncio
async def test_apply_crm_batch_change_marks_unknown_when_write_result_is_truncated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    base_artifact = _batch_artifact()
    content = dict(base_artifact.content)
    records = list(content["records"])
    records.append({**records[1], "record_id": "acct-3", "record_name": "Gamma"})
    content["records"] = records
    artifact = _artifact(artifact_type="crm_batch_change", content=content)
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
            side_effect=[
                _record_snapshot("acct-1", "Acme", {"field-risk": "high"}),
                _record_snapshot("acct-2", "Beta", {"field-risk": "high"}),
                _record_snapshot("acct-3", "Gamma", {"field-risk": "high"}),
            ]
        ),
    )
    monkeypatch.setattr(
        tool_actions,
        "execute_artifact_tool_mutation",
        AsyncMock(
            return_value={
                "success": True,
                "operation": "update",
                "object_type": "accounts",
                "summary": _batch_summary(succeeded=2),
                "results": [
                    _batch_row(0, "acct-1", "Acme"),
                    _batch_row(1, "acct-2", "Beta"),
                ],
            }
        ),
    )
    complete = AsyncMock()
    monkeypatch.setattr(crm_drafts, "complete_artifact_tool_action", complete)

    with pytest.raises(HTTPException) as exc_info:
        await crm_drafts.apply_crm_batch_change(
            artifact_id=artifact.id,
            body=_review_body(artifact),
            current_user=_test_user(),
            credentials=None,
            require_artifact=_require_artifact(artifact),
        )

    assert exc_info.value.status_code == 502
    tool_actions.mark_artifact_tool_action_outcome_unknown.assert_awaited_once()
    complete.assert_not_awaited()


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
    complete = AsyncMock(
        return_value=ArtifactToolActionCompletion(
            artifact=artifact,
            action_events=(),
            resolved_review_marker_id="cm_review_1",
        )
    )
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
    assert response.resolved_review_marker_id == "cm_review_1"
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
        AsyncMock(return_value=_record_snapshot("acct-1", "Acme", {"field-renewal-date": None})),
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
        AsyncMock(return_value=_record_snapshot("acct-1", "Acme", {"field-renewal-date": None})),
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
@pytest.mark.parametrize("error_type", ["PRE_MUTATION_INVALID_RESULT", "VALIDATION_ERROR"])
async def test_declared_pre_mutation_tool_error_releases_claim(
    monkeypatch: pytest.MonkeyPatch,
    error_type: str,
) -> None:
    artifact = _batch_artifact()
    config = tool_actions.require_artifact_tool_action_config("crm_batch_change", "apply")
    execute_tool = AsyncMock(
        side_effect=ArtifactToolExecutionError(
            "The reviewed field mapping changed.",
            error_type=error_type,
        )
    )
    mark_unknown = AsyncMock()
    release_claim = AsyncMock()
    monkeypatch.setattr(tool_actions, "execute_artifact_tool", execute_tool)
    monkeypatch.setattr(tool_actions, "try_mark_artifact_tool_action_outcome_unknown", mark_unknown)
    monkeypatch.setattr(tool_actions, "try_release_artifact_tool_action_claim", release_claim)

    with pytest.raises(HTTPException) as exc_info:
        await tool_actions.execute_artifact_tool_mutation(
            artifact=artifact,
            config=config,
            tool_name="batch_update_records",
            arguments={"object_type": "accounts", "updates": []},
            tenant_id="tenant-a",
            user_id=_test_user().user_id,
            pre_mutation_error_types=frozenset({"PRE_MUTATION_INVALID_RESULT", "VALIDATION_ERROR"}),
        )

    assert exc_info.value.status_code == 400
    assert exc_info.value.detail == "The reviewed field mapping changed."
    release_claim.assert_awaited_once_with(artifact.id, config, artifact.content)
    mark_unknown.assert_not_awaited()


@pytest.mark.asyncio
async def test_post_start_invalid_result_marks_outcome_unknown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    artifact = _batch_artifact()
    config = tool_actions.require_artifact_tool_action_config("crm_batch_change", "apply")
    execute_tool = AsyncMock(
        side_effect=ArtifactToolExecutionError(
            "Tool execution returned a malformed terminal event.",
            error_type="INVALID_RESULT",
        )
    )
    mark_unknown = AsyncMock()
    release_claim = AsyncMock()
    monkeypatch.setattr(tool_actions, "execute_artifact_tool", execute_tool)
    monkeypatch.setattr(tool_actions, "try_mark_artifact_tool_action_outcome_unknown", mark_unknown)
    monkeypatch.setattr(tool_actions, "try_release_artifact_tool_action_claim", release_claim)

    with pytest.raises(HTTPException) as exc_info:
        await tool_actions.execute_artifact_tool_mutation(
            artifact=artifact,
            config=config,
            tool_name="batch_update_records",
            arguments={"object_type": "accounts", "updates": []},
            tenant_id="tenant-a",
            user_id=_test_user().user_id,
            pre_mutation_error_types=frozenset({"PRE_MUTATION_INVALID_RESULT", "VALIDATION_ERROR"}),
        )

    assert exc_info.value.status_code == 502
    mark_unknown.assert_awaited_once_with(artifact.id, config, "batch_update_records", artifact.content)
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
        AsyncMock(return_value=_record_snapshot("acct-1", "Acme", {"field-renewal-date": None})),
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
        AsyncMock(return_value=_record_snapshot("acct-1", "Acme", {"field-renewal-date": None})),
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
                resolved_review_marker_id="cm_review_1",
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
    assert response.resolved_review_marker_id == "cm_review_1"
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
