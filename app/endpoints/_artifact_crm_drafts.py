"""Authenticated backend actions for reviewed CRM draft artifacts."""

from __future__ import annotations

import re
from typing import Any, Literal

from fastapi import HTTPException
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import BaseModel, ConfigDict, JsonValue, ValidationError, field_validator
from pydantic.alias_generators import to_camel

from app.endpoints import _artifact_tool_actions as tool_actions
from app.endpoints._artifact_action_helpers import RequireArtifact, queue_goal_progress_for_artifact_state_actions
from app.endpoints._artifact_response import ArtifactResponse, artifact_to_response
from app.endpoints.request_context import set_request_tool_context
from app.middleware.auth0_middleware import AuthenticatedPrincipal
from artifacts.crm_change.schema import CrmChangeContent
from artifacts.draft_custom_field.schema import DraftCustomFieldContent
from framework.artifacts.json_contract import json_values_equal
from framework.artifacts.tool_action_execution import (
    ArtifactToolActionError,
    ArtifactToolExecutionError,
    claim_artifact_tool_action,
    complete_artifact_tool_action,
    execute_artifact_tool,
)
from framework.database.base import ArtifactData
from framework.logging.enhanced_logger import get_logger

logger = get_logger()

_CAMEL_WORD_BOUNDARY = re.compile(r"([a-z0-9])([A-Z])")
_ACRONYM_BOUNDARY = re.compile(r"([A-Z]+)([A-Z][a-z])")
_MISSING = object()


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

    status: Literal["pending", "skipped"]
    target_crms: list[str]
    ids: list[str]


class CrmWriteResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    success: Literal[True]
    object_type: Literal["accounts", "contacts", "opportunities"]
    record_id: str
    writeback: CrmWritebackResult
    record: JsonValue | None = None

    @field_validator("record_id")
    @classmethod
    def validate_record_id(cls, value: str) -> str:
        if not value or value != value.strip():
            raise ValueError("record_id must be a non-empty exact string")
        return value


class CustomFieldCreateResponse(BaseModel):
    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True, extra="forbid")

    success: Literal[True]
    artifact_id: str
    field: CustomFieldResult
    already_created: bool = False
    artifact: ArtifactResponse


class _CrmRecordSnapshotConflict(ValueError):
    pass


def _record_names_match(left: str, right: str) -> bool:
    return " ".join(left.split()).casefold() == " ".join(right.split()).casefold()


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


def _snake_case(value: str) -> str:
    with_acronym_boundaries = _ACRONYM_BOUNDARY.sub(r"\1_\2", value)
    return _CAMEL_WORD_BOUNDARY.sub(r"\1_\2", with_acronym_boundaries).lower()


def _current_record_field_value(record: dict[str, Any], field_name: str) -> Any:
    snake_name = _snake_case(field_name)
    for key in (field_name, snake_name):
        if key in record:
            return record[key]

    custom_fields = record.get("custom_fields")
    if isinstance(custom_fields, dict):
        for key in (field_name, snake_name):
            field = custom_fields.get(key)
            if isinstance(field, dict) and "value" in field:
                return field["value"]
            if field is not None:
                return field

    source_record = record.get("source_record")
    if isinstance(source_record, dict) and field_name in source_record:
        return source_record[field_name]
    return _MISSING


async def _verify_reviewed_record_snapshot(
    artifact: ArtifactData,
    *,
    content: CrmChangeContent,
    tenant_id: str,
    user_id: str,
) -> None:
    if content.operation == "create":
        return
    assert content.record_id is not None
    tool_result = await execute_artifact_tool(
        artifact=artifact,
        action_name="apply",
        tool_name="get_record",
        arguments={
            "object_type": content.object_type,
            "record_id": content.record_id,
        },
        tenant_id=tenant_id,
        user_id=user_id,
    )
    if not isinstance(tool_result, dict) or not isinstance(tool_result.get("record"), dict):
        raise ArtifactToolExecutionError("get_record returned an invalid result.", error_type="INVALID_RESULT")
    record = tool_result["record"]
    returned_id = tool_actions.require_exact_tool_result_string(record.get("id"), field_name="record.id")
    if returned_id != content.record_id:
        raise _CrmRecordSnapshotConflict("The record identity no longer matches this reviewed artifact.")

    current_name = _record_display_name(content.object_type, record)
    if current_name is None or not _record_names_match(current_name, content.record_name):
        raise _CrmRecordSnapshotConflict("The record name changed. Review a fresh CRM change before continuing.")

    if content.operation != "update":
        return
    for change in content.changes:
        current_value = _current_record_field_value(record, change.field)
        if current_value is _MISSING:
            raise _CrmRecordSnapshotConflict(
                f"The current value for {change.label or change.field} could not be verified."
            )
        if not json_values_equal(current_value, change.old_value):
            raise _CrmRecordSnapshotConflict(
                f"{change.label or change.field} changed after this artifact was drafted. Review the latest value."
            )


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
        except Exception as exc:
            await tool_actions.try_release_artifact_tool_action_claim(artifact_id, config, expected_content)
            raise tool_actions.to_artifact_action_http_error(exc) from exc
        try:
            await _verify_reviewed_record_snapshot(
                action_claim.artifact,
                content=content,
                tenant_id=current_user.tenant_name,
                user_id=current_user.user_id,
            )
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
            completion = await complete_artifact_tool_action(
                artifact_id,
                config=config,
                expected_content=expected_content,
                tool_name=tool_name,
                result_state={
                    "applied_record_id": record_id,
                    "writeback_status": write_result.writeback.status,
                    "writeback_target_crms": write_result.writeback.target_crms,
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
            source="apply_crm_change",
        )
        return CrmChangeApplyResponse(
            success=True,
            artifact_id=artifact_id,
            operation=content.operation,
            record_id=record_id,
            artifact=artifact_to_response(completion.artifact),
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
        )
    except HTTPException:
        raise
    except Exception as exc:
        logger.error(f"Failed to create custom field artifact_id={artifact_id}", exc_info=True)
        raise tool_actions.to_artifact_action_http_error(exc) from exc


__all__ = [
    "CrmChangeApplyRequest",
    "CrmChangeApplyResponse",
    "CustomFieldCreateRequest",
    "CustomFieldCreateResponse",
    "CustomFieldResult",
    "apply_crm_change",
    "create_custom_field_from_draft",
]
