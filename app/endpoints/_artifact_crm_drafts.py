"""Authenticated backend actions for reviewed CRM draft artifacts."""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from contextlib import suppress
from typing import Any, Literal

from fastapi import HTTPException
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import BaseModel, ConfigDict, JsonValue, ValidationError, field_validator, model_validator
from pydantic.alias_generators import to_camel

from app.endpoints import _artifact_tool_actions as tool_actions
from app.endpoints._artifact_action_helpers import RequireArtifact, queue_goal_progress_for_artifact_state_actions
from app.endpoints._artifact_response import ArtifactResponse, artifact_to_response
from app.endpoints.request_context import set_request_tool_context
from app.middleware.auth0_middleware import AuthenticatedPrincipal
from artifacts.crm_batch_change.schema import (
    CrmBatchApplyResult,
    CrmBatchChangeContent,
    CrmBatchToolResult,
)
from artifacts.crm_change.schema import CrmChangeContent, CrmFieldChange
from artifacts.draft_custom_field.schema import DraftCustomFieldContent
from framework.artifacts.action_specs import ArtifactToolActionConfig
from framework.artifacts.json_contract import json_values_equal
from framework.artifacts.tool_action_execution import (
    ArtifactToolActionError,
    ArtifactToolExecutionError,
    claim_artifact_tool_action,
    complete_artifact_tool_action,
    execute_artifact_tool,
    mark_artifact_tool_action_outcome_unknown,
)
from framework.database.base import ArtifactData
from framework.logging.enhanced_logger import get_logger

logger = get_logger()

_BATCH_SNAPSHOT_CONCURRENCY = 10


async def _release_pre_mutation_claim_after_cancellation(
    artifact_id: str,
    config: ArtifactToolActionConfig,
    expected_content: dict[str, Any],
) -> None:
    cleanup = asyncio.create_task(
        tool_actions.try_release_artifact_tool_action_claim(artifact_id, config, expected_content)
    )
    with suppress(asyncio.CancelledError):
        await asyncio.shield(cleanup)


class CrmBatchChangeApplyRequest(BaseModel):
    """Exact batch CRM change content the user reviewed."""

    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True, extra="forbid")

    expected_content: CrmBatchChangeContent

    @field_validator("expected_content", mode="before")
    @classmethod
    def reject_string_encoded_records(cls, value: Any) -> Any:
        if isinstance(value, dict) and isinstance(value.get("records"), str):
            raise ValueError("expected_content.records must be a JSON array")
        return value


class CrmChangeApplyRequest(BaseModel):
    """Exact CRM change content the user reviewed."""

    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True, extra="forbid")

    expected_content: CrmChangeContent

    @field_validator("expected_content", mode="before")
    @classmethod
    def reject_string_encoded_changes(cls, value: Any) -> Any:
        if isinstance(value, dict) and isinstance(value.get("changes"), str):
            raise ValueError("expected_content.changes must be a JSON array")
        return value


class CustomFieldCreateRequest(BaseModel):
    """Exact custom-field draft content the user reviewed."""

    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True, extra="forbid")

    expected_content: DraftCustomFieldContent

    @field_validator("expected_content", mode="before")
    @classmethod
    def reject_string_encoded_options(cls, value: Any) -> Any:
        if isinstance(value, dict) and isinstance(value.get("options"), str):
            raise ValueError("expected_content.options must be a JSON array")
        return value


class CrmChangeApplyResponse(BaseModel):
    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True, extra="forbid")

    success: Literal[True]
    artifact_id: str
    operation: Literal["create", "update", "delete"]
    record_id: str
    already_applied: bool = False
    artifact: ArtifactResponse
    resolved_review_marker_id: str | None = None


class CrmBatchChangeApplyResponse(BaseModel):
    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True, extra="forbid")

    success: Literal[True]
    artifact_id: str
    batch_result: CrmBatchApplyResult
    already_applied: bool = False
    artifact: ArtifactResponse
    resolved_review_marker_id: str | None = None


class CustomFieldResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    name: str
    label: str
    type: str
    object_type: Literal["accounts", "contacts", "opportunities"]
    options: list[JsonValue]
    snowflake_column_name: str | None
    snowflake_synced: bool | None

    @field_validator("id", "name", "label", "type", "snowflake_column_name")
    @classmethod
    def validate_exact_result_string(cls, value: str | None) -> str | None:
        if value is not None and (not value or value != value.strip()):
            raise ValueError("custom field result strings must be non-empty and exact")
        return value


class CrmWritebackResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: Literal["completed", "skipped", "failed", "unknown"]
    target_crms: list[str]
    ids: list[str]
    error: str | None

    @field_validator("error")
    @classmethod
    def validate_exact_error(cls, value: str | None) -> str | None:
        if value is not None and (not value or value != value.strip()):
            raise ValueError("writeback.error must be a non-empty exact string")
        return value


class CrmWriteResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    success: bool
    syncly_persisted: Literal[True]
    outcome_unknown: bool
    object_type: Literal["accounts", "contacts", "opportunities"]
    record_id: str
    writeback: CrmWritebackResult
    search_index_success: bool
    crm_writeback_partial: bool | None
    record: JsonValue | None = None

    @field_validator("record_id")
    @classmethod
    def validate_record_id(cls, value: str) -> str:
        if not value or value != value.strip():
            raise ValueError("record_id must be a non-empty exact string")
        return value

    @model_validator(mode="after")
    def validate_outcome(self) -> CrmWriteResult:
        if self.outcome_unknown != (self.writeback.status == "unknown"):
            raise ValueError("unknown record outcomes require writeback.status=unknown")
        if self.success != (self.writeback.status in {"completed", "skipped"} and self.search_index_success):
            raise ValueError("record success must match the confirmed lifecycle outcome")
        if self.writeback.status in {"failed", "unknown"} and self.writeback.error is None:
            raise ValueError("unconfirmed downstream outcomes require an exact error")
        if self.writeback.status in {"completed", "skipped"} and self.writeback.error is not None:
            raise ValueError("confirmed record outcomes cannot include an error")
        if self.crm_writeback_partial is not None and self.writeback.status != "failed":
            raise ValueError("partial CRM state is only valid for a failed writeback")
        return self


class CustomFieldCreateResponse(BaseModel):
    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True, extra="forbid")

    success: Literal[True]
    artifact_id: str
    field: CustomFieldResult
    already_created: bool = False
    artifact: ArtifactResponse
    resolved_review_marker_id: str | None = None


class _CrmRecordSnapshotConflict(ValueError):
    pass


def _record_display_name(object_type: str, record: dict[str, Any]) -> str | None:
    if object_type in {"accounts", "opportunities"}:
        value = record.get("name")
        return value if isinstance(value, str) and value else None
    first_name = record.get("first_name")
    last_name = record.get("last_name")
    pieces = [value for value in (first_name, last_name) if isinstance(value, str) and value]
    if pieces:
        return " ".join(pieces)
    email = record.get("email")
    return email if isinstance(email, str) and email else None


async def _verify_reviewed_record_snapshot(
    artifact: ArtifactData,
    *,
    object_type: str,
    record_id: str,
    record_name: str,
    changes: Sequence[CrmFieldChange],
    tenant_id: str,
    user_id: str,
) -> None:
    tool_result = await execute_artifact_tool(
        artifact=artifact,
        action_name="apply",
        tool_name="get_record",
        arguments={
            "object_type": object_type,
            "record_id": record_id,
        },
        tenant_id=tenant_id,
        user_id=user_id,
    )
    if not isinstance(tool_result, dict) or not isinstance(tool_result.get("record"), dict):
        raise ArtifactToolExecutionError("get_record returned an invalid result.", error_type="INVALID_RESULT")
    record = tool_result["record"]
    returned_id = tool_actions.require_exact_tool_result_string(record.get("id"), field_name="record.id")
    if returned_id != record_id:
        raise _CrmRecordSnapshotConflict("The record identity no longer matches this reviewed artifact.")

    current_name = _record_display_name(object_type, record)
    if current_name != record_name:
        raise _CrmRecordSnapshotConflict("The record name changed. Review a fresh CRM change before continuing.")

    field_values_by_id = record.get("field_values_by_id")
    if not isinstance(field_values_by_id, dict):
        raise ArtifactToolExecutionError(
            "get_record returned an invalid field_values_by_id result.", error_type="INVALID_RESULT"
        )
    for change in changes:
        if change.field_id not in field_values_by_id:
            raise _CrmRecordSnapshotConflict(f"The current value for {change.label} could not be verified.")
        if not json_values_equal(field_values_by_id[change.field_id], change.old_value):
            raise _CrmRecordSnapshotConflict(
                f"{change.label} changed after this artifact was drafted. Review the latest value."
            )


async def _verify_reviewed_batch_snapshot(
    artifact: ArtifactData,
    *,
    content: CrmBatchChangeContent,
    tenant_id: str,
    user_id: str,
) -> None:
    semaphore = asyncio.Semaphore(_BATCH_SNAPSHOT_CONCURRENCY)

    async def verify_record(index: int) -> None:
        record = content.records[index]
        try:
            async with semaphore:
                await _verify_reviewed_record_snapshot(
                    artifact,
                    object_type=content.object_type,
                    record_id=record.record_id,
                    record_name=record.record_name,
                    changes=record.changes,
                    tenant_id=tenant_id,
                    user_id=user_id,
                )
        except _CrmRecordSnapshotConflict as exc:
            raise _CrmRecordSnapshotConflict(f"{record.record_name}: {exc}") from exc

    outcomes = await asyncio.gather(
        *(verify_record(index) for index in range(len(content.records))),
        return_exceptions=True,
    )
    for outcome in outcomes:
        if isinstance(outcome, BaseException):
            raise outcome


def _validate_batch_tool_result(
    tool_result: Any,
    *,
    content: CrmBatchChangeContent,
) -> CrmBatchApplyResult:
    try:
        validated = CrmBatchToolResult.model_validate(tool_result)
    except ValidationError as exc:
        raise ArtifactToolExecutionError(
            "Batch CRM write returned an invalid response.",
            error_type="INVALID_RESULT",
        ) from exc
    if validated.object_type != content.object_type:
        raise ArtifactToolExecutionError(
            "Batch CRM write returned a different object_type.",
            error_type="INVALID_RESULT",
        )
    if validated.summary.requested != len(content.records):
        raise ArtifactToolExecutionError(
            "Batch CRM write returned a different record count.",
            error_type="INVALID_RESULT",
        )
    for row in validated.results:
        reviewed_record = content.records[row.index]
        if row.id != reviewed_record.record_id or row.name != reviewed_record.record_name:
            raise ArtifactToolExecutionError(
                "Batch CRM write returned different record metadata.",
                error_type="INVALID_RESULT",
            )
        reviewed_fields = {change.field: change.new_value for change in reviewed_record.changes}
        if not set(row.fields).issubset(reviewed_fields) or any(
            not json_values_equal(value, reviewed_fields[field_name]) for field_name, value in row.fields.items()
        ):
            raise ArtifactToolExecutionError(
                "Batch CRM write returned fields outside the reviewed change.",
                error_type="INVALID_RESULT",
            )
        if row.ok and row.fields != reviewed_fields:
            raise ArtifactToolExecutionError(
                "Batch CRM write did not confirm every reviewed field.",
                error_type="INVALID_RESULT",
            )
    return CrmBatchApplyResult.model_validate(validated.model_dump(mode="json", exclude={"success"}))


async def apply_crm_batch_change(
    *,
    artifact_id: str,
    body: CrmBatchChangeApplyRequest,
    current_user: AuthenticatedPrincipal,
    credentials: HTTPAuthorizationCredentials | None,
    require_artifact: RequireArtifact,
) -> CrmBatchChangeApplyResponse:
    artifact = await tool_actions.require_writable_artifact(
        artifact_id=artifact_id,
        artifact_type="crm_batch_change",
        current_user=current_user,
        require_artifact=require_artifact,
    )
    expected_content = body.expected_content.model_dump(mode="json")
    config = tool_actions.require_artifact_tool_action_config("crm_batch_change", "apply")

    try:
        action_claim = await claim_artifact_tool_action(
            artifact,
            config=config,
            expected_content=expected_content,
        )
        content = CrmBatchChangeContent.model_validate(action_claim.artifact.content)
        if action_claim.already_completed:
            state = action_claim.artifact.state
            if not isinstance(state, dict):
                raise ArtifactToolActionError("Completed batch CRM state must be an object.")
            try:
                result = CrmBatchApplyResult.model_validate(state.get("batch_result"))
            except ValidationError as exc:
                raise ArtifactToolActionError("Completed batch CRM state is missing its exact result.") from exc
            return CrmBatchChangeApplyResponse(
                success=True,
                artifact_id=artifact_id,
                batch_result=result,
                already_applied=True,
                artifact=artifact_to_response(action_claim.artifact),
            )

        try:
            await set_request_tool_context(current_user=current_user, credentials=credentials)
        except asyncio.CancelledError:
            await _release_pre_mutation_claim_after_cancellation(artifact_id, config, expected_content)
            raise
        except Exception as exc:
            await tool_actions.try_release_artifact_tool_action_claim(artifact_id, config, expected_content)
            raise tool_actions.to_artifact_action_http_error(exc) from exc
        try:
            await _verify_reviewed_batch_snapshot(
                action_claim.artifact,
                content=content,
                tenant_id=current_user.tenant_name,
                user_id=current_user.user_id,
            )
        except asyncio.CancelledError:
            await _release_pre_mutation_claim_after_cancellation(artifact_id, config, expected_content)
            raise
        except _CrmRecordSnapshotConflict as exc:
            await tool_actions.try_release_artifact_tool_action_claim(artifact_id, config, expected_content)
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except Exception as exc:
            await tool_actions.try_release_artifact_tool_action_claim(artifact_id, config, expected_content)
            raise tool_actions.to_artifact_action_http_error(exc) from exc

        updates = [
            {
                "record_id": record.record_id,
                "record_name": record.record_name,
                "fields": {change.field: change.new_value for change in record.changes},
                "field_ids": {change.field: change.field_id for change in record.changes},
                "field_types": {change.field: change.field_type for change in record.changes},
            }
            for record in content.records
        ]
        tool_name = "batch_update_records"
        tool_result = await tool_actions.execute_artifact_tool_mutation(
            artifact=action_claim.artifact,
            config=config,
            tool_name=tool_name,
            arguments={
                "object_type": content.object_type,
                "updates": updates,
            },
            tenant_id=current_user.tenant_name,
            user_id=current_user.user_id,
            pre_mutation_error_types=frozenset({"PRE_MUTATION_INVALID_RESULT", "VALIDATION_ERROR"}),
        )

        result_state: dict[str, Any] | None = None
        try:
            result = _validate_batch_tool_result(tool_result, content=content)
            result_state = {"batch_result": result.model_dump(mode="json")}
            if result.summary.outcome_unknown:
                outcome_unknown_artifact = await mark_artifact_tool_action_outcome_unknown(
                    artifact_id,
                    config=config,
                    tool_name=tool_name,
                    expected_content=expected_content,
                    result_state=result_state,
                )
                return CrmBatchChangeApplyResponse(
                    success=True,
                    artifact_id=artifact_id,
                    batch_result=result,
                    artifact=artifact_to_response(outcome_unknown_artifact),
                )
            completion = await complete_artifact_tool_action(
                artifact_id,
                config=config,
                expected_content=expected_content,
                tool_name=tool_name,
                result_state=result_state,
            )
        except Exception as exc:
            await tool_actions.try_mark_artifact_tool_action_outcome_unknown(
                artifact_id,
                config,
                tool_name,
                expected_content,
                result_state=result_state,
            )
            raise tool_actions.to_artifact_action_http_error(exc) from exc

        await queue_goal_progress_for_artifact_state_actions(
            conversation_id=completion.artifact.conversation_id,
            action_events=completion.action_events,
            current_user=current_user,
            credentials=credentials,
            source="apply_crm_batch_change",
        )
        return CrmBatchChangeApplyResponse(
            success=True,
            artifact_id=artifact_id,
            batch_result=result,
            artifact=artifact_to_response(completion.artifact),
            resolved_review_marker_id=completion.resolved_review_marker_id,
        )
    except HTTPException:
        raise
    except Exception as exc:
        logger.error(f"Failed to apply batch CRM change artifact_id={artifact_id}", exc_info=True)
        raise tool_actions.to_artifact_action_http_error(exc) from exc


async def apply_crm_change(
    *,
    artifact_id: str,
    body: CrmChangeApplyRequest,
    current_user: AuthenticatedPrincipal,
    credentials: HTTPAuthorizationCredentials | None,
    require_artifact: RequireArtifact,
) -> CrmChangeApplyResponse:
    artifact = await tool_actions.require_writable_artifact(
        artifact_id=artifact_id,
        artifact_type="crm_change",
        current_user=current_user,
        require_artifact=require_artifact,
    )
    expected_content = body.expected_content.model_dump(mode="json")
    config = tool_actions.require_artifact_tool_action_config("crm_change", "apply")

    try:
        action_claim = await claim_artifact_tool_action(
            artifact,
            config=config,
            expected_content=expected_content,
        )
        content = CrmChangeContent.model_validate(action_claim.artifact.content)
        if action_claim.already_completed:
            state = action_claim.artifact.state if isinstance(action_claim.artifact.state, dict) else {}
            return CrmChangeApplyResponse(
                success=True,
                artifact_id=artifact_id,
                operation=content.operation,
                record_id=tool_actions.require_exact_tool_result_string(
                    state.get("applied_record_id"),
                    field_name="applied_record_id",
                ),
                already_applied=True,
                artifact=artifact_to_response(action_claim.artifact),
            )

        try:
            await set_request_tool_context(current_user=current_user, credentials=credentials)
        except asyncio.CancelledError:
            await _release_pre_mutation_claim_after_cancellation(artifact_id, config, expected_content)
            raise
        except Exception as exc:
            await tool_actions.try_release_artifact_tool_action_claim(artifact_id, config, expected_content)
            raise tool_actions.to_artifact_action_http_error(exc) from exc
        try:
            if content.operation != "create":
                assert content.record_id is not None
                await _verify_reviewed_record_snapshot(
                    action_claim.artifact,
                    object_type=content.object_type,
                    record_id=content.record_id,
                    record_name=content.record_name,
                    changes=content.changes,
                    tenant_id=current_user.tenant_name,
                    user_id=current_user.user_id,
                )
        except asyncio.CancelledError:
            await _release_pre_mutation_claim_after_cancellation(artifact_id, config, expected_content)
            raise
        except _CrmRecordSnapshotConflict as exc:
            await tool_actions.try_release_artifact_tool_action_claim(artifact_id, config, expected_content)
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ArtifactToolActionError as exc:
            await tool_actions.try_release_artifact_tool_action_claim(artifact_id, config, expected_content)
            raise tool_actions.to_artifact_action_http_error(exc) from exc

        field_updates = {change.field: change.new_value for change in content.changes}
        tool_name = {
            "create": "create_record",
            "update": "update_record",
            "delete": "delete_record",
        }[content.operation]
        arguments: dict[str, Any] = {"object_type": content.object_type}
        if content.operation in {"create", "update"}:
            arguments["fields"] = field_updates
        if content.record_id is not None:
            arguments["record_id"] = content.record_id

        tool_result = await tool_actions.execute_artifact_tool_mutation(
            artifact=action_claim.artifact,
            config=config,
            tool_name=tool_name,
            arguments=arguments,
            tenant_id=current_user.tenant_name,
            user_id=current_user.user_id,
        )

        try:
            try:
                write_result = CrmWriteResult.model_validate(tool_result)
            except ValidationError as exc:
                raise ArtifactToolExecutionError(
                    "CRM write returned an invalid response.",
                    error_type="INVALID_RESULT",
                ) from exc
            if write_result.object_type != content.object_type:
                raise ArtifactToolExecutionError(
                    "CRM write returned a different object_type.",
                    error_type="INVALID_RESULT",
                )
            record_id = write_result.record_id
            if content.record_id is not None and record_id != content.record_id:
                raise ArtifactToolExecutionError(
                    "CRM write returned a different record_id.",
                    error_type="INVALID_RESULT",
                )
            result_state = {
                "applied_record_id": record_id,
                "writeback_status": write_result.writeback.status,
                "writeback_target_crms": write_result.writeback.target_crms,
                "writeback_error": write_result.writeback.error,
                "search_index_success": write_result.search_index_success,
                "crm_writeback_partial": write_result.crm_writeback_partial,
            }
            if write_result.outcome_unknown:
                outcome_unknown_artifact = await mark_artifact_tool_action_outcome_unknown(
                    artifact_id,
                    config=config,
                    tool_name=tool_name,
                    expected_content=expected_content,
                    result_state=result_state,
                )
                return CrmChangeApplyResponse(
                    success=True,
                    artifact_id=artifact_id,
                    operation=content.operation,
                    record_id=record_id,
                    artifact=artifact_to_response(outcome_unknown_artifact),
                )
            completion = await complete_artifact_tool_action(
                artifact_id,
                config=config,
                expected_content=expected_content,
                tool_name=tool_name,
                result_state=result_state,
            )
        except Exception as exc:
            await tool_actions.try_mark_artifact_tool_action_outcome_unknown(
                artifact_id,
                config,
                tool_name,
                expected_content,
            )
            raise tool_actions.to_artifact_action_http_error(exc) from exc

        await queue_goal_progress_for_artifact_state_actions(
            conversation_id=completion.artifact.conversation_id,
            action_events=completion.action_events,
            current_user=current_user,
            credentials=credentials,
            source="apply_crm_change",
        )
        return CrmChangeApplyResponse(
            success=True,
            artifact_id=artifact_id,
            operation=content.operation,
            record_id=record_id,
            artifact=artifact_to_response(completion.artifact),
            resolved_review_marker_id=completion.resolved_review_marker_id,
        )
    except HTTPException:
        raise
    except Exception as exc:
        logger.error(f"Failed to apply CRM change artifact_id={artifact_id}", exc_info=True)
        raise tool_actions.to_artifact_action_http_error(exc) from exc


async def create_custom_field_from_draft(
    *,
    artifact_id: str,
    body: CustomFieldCreateRequest,
    current_user: AuthenticatedPrincipal,
    credentials: HTTPAuthorizationCredentials | None,
    require_artifact: RequireArtifact,
) -> CustomFieldCreateResponse:
    artifact = await tool_actions.require_writable_artifact(
        artifact_id=artifact_id,
        artifact_type="draft_custom_field",
        current_user=current_user,
        require_artifact=require_artifact,
    )
    expected_content = body.expected_content.model_dump(mode="json")
    config = tool_actions.require_artifact_tool_action_config("draft_custom_field", "create")

    try:
        action_claim = await claim_artifact_tool_action(
            artifact,
            config=config,
            expected_content=expected_content,
        )
        content = DraftCustomFieldContent.model_validate(action_claim.artifact.content)
        if action_claim.already_completed:
            state = action_claim.artifact.state if isinstance(action_claim.artifact.state, dict) else {}
            try:
                field = CustomFieldResult.model_validate(state.get("created_field"))
            except ValidationError as exc:
                raise ArtifactToolActionError("Completed custom field state is missing its exact result.") from exc
            return CustomFieldCreateResponse(
                success=True,
                artifact_id=artifact_id,
                field=field,
                already_created=True,
                artifact=artifact_to_response(action_claim.artifact),
            )

        try:
            await set_request_tool_context(current_user=current_user, credentials=credentials)
        except asyncio.CancelledError:
            await _release_pre_mutation_claim_after_cancellation(artifact_id, config, expected_content)
            raise
        except Exception as exc:
            await tool_actions.try_release_artifact_tool_action_claim(artifact_id, config, expected_content)
            raise tool_actions.to_artifact_action_http_error(exc) from exc
        tool_name = "create_custom_field"
        tool_result = await tool_actions.execute_artifact_tool_mutation(
            artifact=action_claim.artifact,
            config=config,
            tool_name=tool_name,
            arguments={
                "object_type": content.object_type,
                "label": content.label,
                "field_type": content.field_type,
                "description": content.description,
                "options": content.options or None,
            },
            tenant_id=current_user.tenant_name,
            user_id=current_user.user_id,
        )

        try:
            if not isinstance(tool_result, dict) or not isinstance(tool_result.get("field"), dict):
                raise ArtifactToolExecutionError(
                    "Custom field write returned an invalid response.",
                    error_type="INVALID_RESULT",
                )
            try:
                field = CustomFieldResult.model_validate(tool_result["field"])
            except ValidationError as exc:
                raise ArtifactToolExecutionError(
                    "Custom field write returned an invalid response.",
                    error_type="INVALID_RESULT",
                ) from exc
            if field.object_type != content.object_type:
                raise ArtifactToolExecutionError(
                    "Custom field write returned a different object_type.",
                    error_type="INVALID_RESULT",
                )
            field_id = field.id
            field_state = field.model_dump(mode="json")
            completion = await complete_artifact_tool_action(
                artifact_id,
                config=config,
                expected_content=expected_content,
                tool_name=tool_name,
                result_state={
                    "created_field_id": field_id,
                    "created_field_name": field.name,
                    "created_field": field_state,
                    "warehouse_synced": field.snowflake_synced,
                },
            )
        except Exception as exc:
            await tool_actions.try_mark_artifact_tool_action_outcome_unknown(
                artifact_id,
                config,
                tool_name,
                expected_content,
            )
            raise tool_actions.to_artifact_action_http_error(exc) from exc
        await queue_goal_progress_for_artifact_state_actions(
            conversation_id=completion.artifact.conversation_id,
            action_events=completion.action_events,
            current_user=current_user,
            credentials=credentials,
            source="create_custom_field",
        )
        return CustomFieldCreateResponse(
            success=True,
            artifact_id=artifact_id,
            field=field,
            artifact=artifact_to_response(completion.artifact),
            resolved_review_marker_id=completion.resolved_review_marker_id,
        )
    except HTTPException:
        raise
    except Exception as exc:
        logger.error(f"Failed to create custom field artifact_id={artifact_id}", exc_info=True)
        raise tool_actions.to_artifact_action_http_error(exc) from exc


__all__ = [
    "CrmBatchChangeApplyRequest",
    "CrmBatchChangeApplyResponse",
    "CrmChangeApplyRequest",
    "CrmChangeApplyResponse",
    "CustomFieldCreateRequest",
    "CustomFieldCreateResponse",
    "CustomFieldResult",
    "apply_crm_batch_change",
    "apply_crm_change",
    "create_custom_field_from_draft",
]
