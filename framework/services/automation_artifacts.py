"""Helpers for the backend-owned automation artifact."""

from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timezone
import hashlib
import json
from typing import Any
import uuid

from sqlalchemy.exc import IntegrityError

from framework.artifacts.context_writer import build_artifact_action_event_payload
from framework.database.base import ArtifactData
from framework.services.artifact_service import ArtifactService

AUTOMATION_ARTIFACT_TYPE = "automation"
AUTOMATION_ARTIFACT_LABEL = "Automation"
_AUTOMATION_ACTION_DISPLAY_NAMES = {
    "create": "created",
    "update": "updated",
    "launch": "launched",
    "pause": "paused",
    "resume": "resumed",
    "delete": "deleted",
    "run_now": "run queued",
}


def new_automation_artifact_id() -> str:
    return f"art_{uuid.uuid4().hex[:12]}"


def automation_artifact_id_for_call(conversation_id: str, call_id: str) -> str:
    digest = hashlib.sha256(f"{conversation_id}:{call_id}".encode()).hexdigest()
    return f"art_{digest[:12]}"


async def get_automation_artifact(artifact_id: str) -> ArtifactData | None:
    artifact = await ArtifactService.get_artifact(artifact_id)
    if artifact is None:
        return None
    if artifact.artifact_type != AUTOMATION_ARTIFACT_TYPE:
        return None
    return artifact


async def claim_automation_artifact_creation(
    *,
    conversation_id: str,
    call_id: str,
    artifact_id: str,
    name: str,
) -> tuple[ArtifactData, bool]:
    try:
        artifact = await ArtifactService.create_artifact_with_context(
            conversation_id=conversation_id,
            artifact_id=artifact_id,
            artifact_type=AUTOMATION_ARTIFACT_TYPE,
            content=automation_creation_claim_content(name),
            state=automation_creation_claim_state(),
            created_by_part_id=call_id,
            validate_content=False,
            write_context=False,
        )
        return artifact, True
    except IntegrityError:
        existing = await get_automation_artifact(artifact_id)
        if existing is None:
            raise
        return existing, False


async def mark_automation_artifact_creation_started(
    *,
    artifact_id: str,
    call_id: str,
    name: str,
) -> ArtifactData | None:
    return await ArtifactService.update_artifact_content_state_with_context(
        artifact_id=artifact_id,
        content=automation_creation_claim_content(name),
        state=automation_creation_claim_state(),
        updated_by_part_id=call_id,
        validate_content=False,
        write_context=False,
    )


async def mark_automation_artifact_creation_failed(
    *,
    artifact_id: str,
    error: str,
) -> ArtifactData | None:
    return await ArtifactService.update_artifact_state(
        artifact_id,
        {
            "last_operation": "create",
            "last_operation_at": _now_iso(),
            "launched": False,
            "paused": False,
            "deleted": False,
            "sync_status": "error",
            "last_error": error,
        },
    )


async def create_automation_artifact(
    *,
    conversation_id: str,
    call_id: str,
    artifact_id: str,
    automation: dict[str, Any],
    operation: str = "create",
) -> ArtifactData:
    return await ArtifactService.create_artifact_with_context(
        conversation_id=conversation_id,
        artifact_id=artifact_id,
        artifact_type=AUTOMATION_ARTIFACT_TYPE,
        content=automation_content(automation),
        state=automation_state(operation=operation, automation=automation),
        created_by_part_id=call_id,
        validate_content=False,
        write_context=True,
    )


async def update_automation_artifact(
    *,
    artifact_id: str,
    call_id: str,
    automation: dict[str, Any],
    operation: str,
    record_action: bool = True,
) -> ArtifactData | None:
    action_display_name = _AUTOMATION_ACTION_DISPLAY_NAMES[operation]
    content = automation_content(automation)
    state = automation_state(operation=operation, automation=automation)
    artifact = await ArtifactService.update_artifact_content_state_with_context(
        artifact_id=artifact_id,
        content=content,
        state=state,
        updated_by_part_id=call_id,
        validate_content=False,
        write_context=True,
    )
    if artifact is not None and record_action:
        event = build_artifact_action_event_payload(
            artifact_id=artifact.id,
            artifact_type=artifact.artifact_type,
            label=AUTOMATION_ARTIFACT_LABEL,
            action_name=operation,
            timestamp=None,
            summary=json.dumps(automation_action_summary(automation), ensure_ascii=False, default=str),
        )
        event["extra_metadata"]["trigger_display"] = f"{AUTOMATION_ARTIFACT_LABEL} {action_display_name}"
        artifact = await ArtifactService.update_artifact_state_and_record_action_events(
            artifact_id,
            state,
            system_events=(event,),
        )
    return artifact


def automation_content(automation: dict[str, Any]) -> dict[str, Any]:
    return deepcopy(automation)


def automation_creation_claim_content(name: str) -> dict[str, Any]:
    return {
        "name": name,
        "status": "CREATING",
    }


def automation_creation_claim_state() -> dict[str, Any]:
    return {
        "last_operation": "create",
        "last_operation_at": _now_iso(),
        "launched": False,
        "paused": False,
        "deleted": False,
        "sync_status": "syncing",
        "last_error": None,
    }


def automation_state(*, operation: str, automation: dict[str, Any]) -> dict[str, Any]:
    status = str(automation.get("status") or "").upper()
    sync_status = "synced" if status else "unknown"
    return {
        "last_operation": operation,
        "last_operation_at": _now_iso(),
        "launched": status == "ACTIVE",
        "paused": status == "PAUSED",
        "deleted": status == "ARCHIVED" or automation.get("deleted") is True,
        "sync_status": sync_status,
        "last_error": automation.get("lastError"),
    }


def automation_action_summary(automation: dict[str, Any]) -> dict[str, Any]:
    return {
        "journeyUuid": automation.get("journeyUuid"),
        "name": automation.get("name"),
        "status": automation.get("status"),
        "route": automation.get("route"),
        "nextRun": automation.get("nextRun"),
        "lastRun": automation.get("lastRun"),
        "lastError": automation.get("lastError"),
    }


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()
