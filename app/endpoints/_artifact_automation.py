"""Automation artifact endpoint helpers."""

from __future__ import annotations

from datetime import datetime
import json
from typing import Annotated, Any, Literal

from fastapi import HTTPException
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import BaseModel, ConfigDict, Field, StrictBool, field_validator, model_validator
from pydantic.alias_generators import to_camel

from app.endpoints.request_context import set_request_tool_context as _set_request_tool_context
from app.middleware.auth0_middleware import AuthenticatedPrincipal
from framework.agent_request_options import AgentRequestOptions
from framework.database.base import ArtifactData
from framework.exceptions import ToolError
from framework.services.access_control_service import require_conversation_access
from framework.services.artifact_service import ARTIFACT_WRITE_ACCESS_LEVEL
from framework.services.automation_api_client import (
    delete_automation_via_api,
    launch_automation_via_api,
    pause_automation_via_api,
    resume_automation_via_api,
    run_automation_now_via_api,
    update_automation_via_api,
)
from framework.services.automation_artifacts import AUTOMATION_ARTIFACT_TYPE, update_automation_artifact

AUTOMATION_ENDPOINT_TEXT_MAX_CHARS = 255
AUTOMATION_ENDPOINT_JSON_MAX_BYTES = 20_000
AUTOMATION_ENDPOINT_JSON_MAX_DEPTH = 8
AutomationEndpointText = Annotated[str, Field(strict=True, min_length=1, max_length=AUTOMATION_ENDPOINT_TEXT_MAX_CHARS)]


def _validate_exact_text(value: str | None, field_name: str) -> str | None:
    if value is None:
        return None
    if value != value.strip():
        raise ValueError(f"{field_name} cannot include leading or trailing whitespace")
    return value


def _validate_iso_datetime_text(value: str | None, field_name: str) -> str | None:
    text = _validate_exact_text(value, field_name)
    if text is None:
        return None
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as exc:
        raise ValueError(f"{field_name} must be an ISO datetime") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError(f"{field_name} must include a timezone")
    return text


def _validate_json_bounds(value: Any, field_name: str) -> None:
    def _walk(node: Any, depth: int) -> None:
        if depth > AUTOMATION_ENDPOINT_JSON_MAX_DEPTH:
            raise ValueError(f"{field_name} cannot exceed depth {AUTOMATION_ENDPOINT_JSON_MAX_DEPTH}")
        if isinstance(node, dict):
            for key, child in node.items():
                if not isinstance(key, str) or not key:
                    raise ValueError(f"{field_name} keys must be non-empty strings")
                _walk(child, depth + 1)
            return
        if isinstance(node, list):
            for child in node:
                _walk(child, depth + 1)
            return
        if isinstance(node, str | int | float | bool) or node is None:
            return
        raise ValueError(f"{field_name} must contain only JSON-compatible values")

    _walk(value, 0)
    try:
        encoded = json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field_name} must contain only JSON-compatible values") from exc
    if len(encoded.encode("utf-8")) > AUTOMATION_ENDPOINT_JSON_MAX_BYTES:
        raise ValueError(f"{field_name} cannot exceed {AUTOMATION_ENDPOINT_JSON_MAX_BYTES} bytes")


class AutomationReferenceRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: Literal["conversation"]
    id: AutomationEndpointText

    @field_validator("id")
    @classmethod
    def validate_exact_id(cls, value: str, info):
        return _validate_exact_text(value, info.field_name)


class AutomationMetadataRequest(BaseModel):
    model_config = ConfigDict(alias_generator=to_camel, extra="forbid", populate_by_name=True)

    source: AutomationReferenceRequest | None = None
    target: AutomationReferenceRequest | None = None
    artifact_id: AutomationEndpointText | None = Field(default=None, alias="artifactId")

    @field_validator("artifact_id")
    @classmethod
    def validate_artifact_id(cls, value: str | None, info):
        return _validate_exact_text(value, info.field_name)

    @model_validator(mode="after")
    def validate_not_empty(self):
        if not self.model_fields_set:
            raise ValueError("metadata must include at least one field")
        return self


class AutomationEventConfigRequest(BaseModel):
    model_config = ConfigDict(alias_generator=to_camel, extra="allow", populate_by_name=True)

    source: AutomationEndpointText
    event_type: AutomationEndpointText = Field(alias="eventType")

    @field_validator("source", "event_type")
    @classmethod
    def validate_exact_strings(cls, value: str, info):
        return _validate_exact_text(value, info.field_name)

    @model_validator(mode="after")
    def validate_event_payload(self):
        payload = self.model_dump(by_alias=True, exclude_unset=True)
        if "expiresAt" in payload:
            raise ValueError("Use expiresAt on trigger instead of eventConfig.expiresAt")
        _validate_json_bounds(payload, "eventConfig")
        return self


class OneTimeAutomationTriggerRequest(BaseModel):
    model_config = ConfigDict(alias_generator=to_camel, extra="forbid", populate_by_name=True)

    kind: Literal["ONE_TIME"]
    run_at: AutomationEndpointText = Field(alias="runAt")

    @field_validator("run_at")
    @classmethod
    def validate_run_at(cls, value: str, info):
        return _validate_iso_datetime_text(value, info.field_name)


class RecurringAutomationTriggerRequest(BaseModel):
    model_config = ConfigDict(alias_generator=to_camel, extra="forbid", populate_by_name=True)

    kind: Literal["RECURRING"]
    schedule: AutomationEndpointText
    timezone: AutomationEndpointText
    run_immediately: StrictBool | None = Field(default=None, alias="runImmediately")
    expires_at: AutomationEndpointText | None = Field(default=None, alias="expiresAt")

    @field_validator("schedule", "timezone")
    @classmethod
    def validate_exact_strings(cls, value: str, info):
        return _validate_exact_text(value, info.field_name)

    @field_validator("expires_at")
    @classmethod
    def validate_expires_at(cls, value: str | None, info):
        return _validate_iso_datetime_text(value, info.field_name)


class EventAutomationTriggerRequest(BaseModel):
    model_config = ConfigDict(alias_generator=to_camel, extra="forbid", populate_by_name=True)

    kind: Literal["EVENT"]
    event_config: AutomationEventConfigRequest = Field(alias="eventConfig")
    expires_at: AutomationEndpointText | None = Field(default=None, alias="expiresAt")

    @field_validator("expires_at")
    @classmethod
    def validate_expires_at(cls, value: str | None, info):
        return _validate_iso_datetime_text(value, info.field_name)


AutomationTriggerRequest = Annotated[
    OneTimeAutomationTriggerRequest | RecurringAutomationTriggerRequest | EventAutomationTriggerRequest,
    Field(discriminator="kind"),
]


class UpdateAutomationFromArtifactRequest(BaseModel):
    model_config = ConfigDict(alias_generator=to_camel, extra="forbid", populate_by_name=True)

    name: AutomationEndpointText | None = None
    object_type: AutomationEndpointText | None = None
    metadata: AutomationMetadataRequest | None = None
    trigger: AutomationTriggerRequest | None = None
    agent_request: AgentRequestOptions | None = Field(default=None, alias="agentRequest")

    @field_validator("name", "object_type")
    @classmethod
    def validate_exact_strings(cls, value: str | None, info):
        return _validate_exact_text(value, info.field_name)

    @model_validator(mode="after")
    def validate_not_empty(self):
        if not self.model_fields_set:
            raise ValueError("update request must include at least one field")
        return self

    @model_validator(mode="after")
    def validate_object_sections_not_null(self):
        for field_name, alias in (
            ("metadata", "metadata"),
            ("trigger", "trigger"),
            ("agent_request", "agentRequest"),
        ):
            if field_name in self.model_fields_set and getattr(self, field_name) is None:
                raise ValueError(f"{alias} cannot be null")
        return self

    @model_validator(mode="after")
    def validate_agent_request_not_empty(self):
        if self.agent_request is not None and not self.agent_request.to_workflow_api_payload():
            raise ValueError("agentRequest must include at least one field")
        return self

    def to_api_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {}
        if "name" in self.model_fields_set:
            payload["name"] = self.name
        if "object_type" in self.model_fields_set:
            payload["objectType"] = self.object_type
        if self.metadata is not None:
            payload["metadata"] = self.metadata.model_dump(by_alias=True, exclude_unset=True, mode="json")
        if self.trigger is not None:
            payload["trigger"] = self.trigger.model_dump(by_alias=True, exclude_unset=True, mode="json")
        if self.agent_request is not None:
            payload["agentRequest"] = self.agent_request.to_workflow_api_payload()
        return payload


class RunAutomationNowFromArtifactRequest(BaseModel):
    model_config = ConfigDict(alias_generator=to_camel, extra="forbid", populate_by_name=True)

    trigger_key: AutomationEndpointText | None = None

    @field_validator("trigger_key")
    @classmethod
    def validate_trigger_key(cls, value: str | None, info):
        return _validate_exact_text(value, info.field_name)


class AutomationFromArtifactResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    success: bool
    message: str | None = None
    error: str | None = None
    artifact_id: str | None = Field(default=None, alias="artifactId")
    automation: dict[str, Any] | None = None


def _response(
    *,
    success: bool,
    artifact_id: str | None = None,
    automation: dict[str, Any] | None = None,
    message: str | None = None,
    error: str | None = None,
) -> AutomationFromArtifactResponse:
    return AutomationFromArtifactResponse(
        success=success,
        message=message,
        error=error,
        artifact_id=artifact_id,
        automation=automation,
    )


def _require_automation_artifact(artifact: ArtifactData, artifact_id: str) -> None:
    if artifact.artifact_type != AUTOMATION_ARTIFACT_TYPE:
        raise HTTPException(status_code=400, detail=f"Artifact {artifact_id} is not an automation artifact")


def _journey_uuid_from_artifact(artifact: ArtifactData) -> str:
    content = artifact.content if isinstance(artifact.content, dict) else {}
    journey_uuid = content.get("journeyUuid")
    if not isinstance(journey_uuid, str) or not journey_uuid or journey_uuid.strip() != journey_uuid:
        raise HTTPException(status_code=400, detail="Automation artifact is missing journeyUuid")
    return journey_uuid


async def _load_artifact_for_action(
    *,
    artifact_id: str,
    current_user: AuthenticatedPrincipal,
    require_artifact,
) -> ArtifactData:
    artifact = await require_artifact(artifact_id)
    await require_conversation_access(
        artifact.conversation_id,
        current_user.user_id,
        required_access_level=ARTIFACT_WRITE_ACCESS_LEVEL,
    )
    _require_automation_artifact(artifact, artifact_id)
    return artifact


async def _persist_result(
    *,
    artifact: ArtifactData,
    current_user: AuthenticatedPrincipal,
    operation: str,
    result: dict[str, Any],
) -> AutomationFromArtifactResponse:
    automation = result["automation"]
    updated = await update_automation_artifact(
        artifact_id=artifact.id,
        call_id=current_user.user_id,
        operation=operation,
        automation=automation,
    )
    if updated is None:
        raise HTTPException(status_code=404, detail=f"Artifact {artifact.id} not found")
    return _response(
        success=True,
        artifact_id=artifact.id,
        automation=automation,
        message=result.get("message") if isinstance(result.get("message"), str) else None,
    )


async def update_automation(
    *,
    artifact_id: str,
    body: UpdateAutomationFromArtifactRequest,
    current_user: AuthenticatedPrincipal,
    credentials: HTTPAuthorizationCredentials | None,
    require_artifact,
) -> AutomationFromArtifactResponse:
    try:
        artifact = await _load_artifact_for_action(
            artifact_id=artifact_id,
            current_user=current_user,
            require_artifact=require_artifact,
        )
        await _set_request_tool_context(current_user=current_user, credentials=credentials)
        payload = body.to_api_payload()
        payload["journeyUuid"] = _journey_uuid_from_artifact(artifact)
        result = await update_automation_via_api(payload, tool_name="update_automation_from_artifact")
        return await _persist_result(
            artifact=artifact,
            current_user=current_user,
            operation="update",
            result=result,
        )
    except ToolError as exc:
        return _response(success=False, artifact_id=artifact_id, error=exc.message)


async def launch_automation(
    *,
    artifact_id: str,
    current_user: AuthenticatedPrincipal,
    credentials: HTTPAuthorizationCredentials | None,
    require_artifact,
) -> AutomationFromArtifactResponse:
    return await _lifecycle_action(
        artifact_id=artifact_id,
        current_user=current_user,
        credentials=credentials,
        require_artifact=require_artifact,
        operation="launch",
        api_call=launch_automation_via_api,
        tool_name="launch_automation_from_artifact",
    )


async def pause_automation(
    *,
    artifact_id: str,
    current_user: AuthenticatedPrincipal,
    credentials: HTTPAuthorizationCredentials | None,
    require_artifact,
) -> AutomationFromArtifactResponse:
    return await _lifecycle_action(
        artifact_id=artifact_id,
        current_user=current_user,
        credentials=credentials,
        require_artifact=require_artifact,
        operation="pause",
        api_call=pause_automation_via_api,
        tool_name="pause_automation_from_artifact",
    )


async def resume_automation(
    *,
    artifact_id: str,
    current_user: AuthenticatedPrincipal,
    credentials: HTTPAuthorizationCredentials | None,
    require_artifact,
) -> AutomationFromArtifactResponse:
    return await _lifecycle_action(
        artifact_id=artifact_id,
        current_user=current_user,
        credentials=credentials,
        require_artifact=require_artifact,
        operation="resume",
        api_call=resume_automation_via_api,
        tool_name="resume_automation_from_artifact",
    )


async def delete_automation(
    *,
    artifact_id: str,
    current_user: AuthenticatedPrincipal,
    credentials: HTTPAuthorizationCredentials | None,
    require_artifact,
) -> AutomationFromArtifactResponse:
    return await _lifecycle_action(
        artifact_id=artifact_id,
        current_user=current_user,
        credentials=credentials,
        require_artifact=require_artifact,
        operation="delete",
        api_call=delete_automation_via_api,
        tool_name="delete_automation_from_artifact",
    )


async def run_automation_now(
    *,
    artifact_id: str,
    body: RunAutomationNowFromArtifactRequest,
    current_user: AuthenticatedPrincipal,
    credentials: HTTPAuthorizationCredentials | None,
    require_artifact,
) -> AutomationFromArtifactResponse:
    try:
        artifact = await _load_artifact_for_action(
            artifact_id=artifact_id,
            current_user=current_user,
            require_artifact=require_artifact,
        )
        await _set_request_tool_context(current_user=current_user, credentials=credentials)
        result = await run_automation_now_via_api(
            _journey_uuid_from_artifact(artifact),
            trigger_key=body.trigger_key,
            tool_name="run_automation_now_from_artifact",
        )
        return await _persist_result(
            artifact=artifact,
            current_user=current_user,
            operation="run_now",
            result=result,
        )
    except ToolError as exc:
        return _response(success=False, artifact_id=artifact_id, error=exc.message)


async def _lifecycle_action(
    *,
    artifact_id: str,
    current_user: AuthenticatedPrincipal,
    credentials: HTTPAuthorizationCredentials | None,
    require_artifact,
    operation: str,
    api_call,
    tool_name: str,
) -> AutomationFromArtifactResponse:
    try:
        artifact = await _load_artifact_for_action(
            artifact_id=artifact_id,
            current_user=current_user,
            require_artifact=require_artifact,
        )
        await _set_request_tool_context(current_user=current_user, credentials=credentials)
        result = await api_call(_journey_uuid_from_artifact(artifact), tool_name=tool_name)
        return await _persist_result(
            artifact=artifact,
            current_user=current_user,
            operation=operation,
            result=result,
        )
    except ToolError as exc:
        return _response(success=False, artifact_id=artifact_id, error=exc.message)
