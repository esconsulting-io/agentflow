"""Turn-boundary validation and persistence for chat selector changes."""

from __future__ import annotations

from typing import Any

from fastapi import HTTPException

from app.endpoints.shared import BaseAgentRequest, get_agent_by_id, logger
from framework.agents.display_name import resolve_agent_display_name
from framework.llm.model_registry import get_model_spec, normalize_supported_model_id
from framework.llm.utils import extract_provider
from framework.security.redaction import redact_value
from framework.services.chat_configuration_events import write_chat_configuration_change_event
from framework.services.tenant_config_service import get_agent_display_name_overrides


def _change_by_kind(request: BaseAgentRequest, kind: str) -> Any | None:
    return next(
        (change for change in request.chat_configuration_changes or [] if change.kind == kind),
        None,
    )


def _agent_display_name(agent: Any, overrides: dict[str, str]) -> str:
    return resolve_agent_display_name(
        name=agent.name,
        decorator_label=agent.config.label,
        tenant_override=overrides.get(agent.name),
    )


def validate_applied_chat_configuration_changes(
    *,
    request: BaseAgentRequest,
    previous_agent_id: str | None,
    target_agent_id: str,
    root_agent_switch_requested: bool,
) -> None:
    """Reject selector provenance that does not match the actual turn target."""
    if root_agent_switch_requested and previous_agent_id is None:
        raise HTTPException(
            status_code=409,
            detail={
                "error_code": "conversation_agent_missing",
                "message": "The existing conversation has no root agent to transition from.",
            },
        )

    root_change = _change_by_kind(request, "root_agent")
    root_change_already_applied = bool(
        root_change is not None and previous_agent_id == target_agent_id and root_change.to_id == target_agent_id
    )
    if root_change is not None and not root_agent_switch_requested and not root_change_already_applied:
        raise HTTPException(
            status_code=400,
            detail={
                "error_code": "invalid_chat_configuration_change",
                "message": "The requested root-agent change was not applied by this turn.",
            },
        )
    if (
        root_change is not None
        and root_agent_switch_requested
        and (root_change.from_id != previous_agent_id or root_change.to_id != target_agent_id)
    ):
        raise HTTPException(
            status_code=400,
            detail={
                "error_code": "invalid_chat_configuration_change",
                "message": "The requested root-agent change does not match the conversation transition.",
            },
        )

    model_change = _change_by_kind(request, "model")
    if model_change is None:
        return
    if request.model is None:
        raise HTTPException(
            status_code=400,
            detail={
                "error_code": "invalid_chat_configuration_change",
                "message": "A model change requires an explicit target model.",
            },
        )
    to_model = normalize_supported_model_id(
        model_change.to_id,
        field_name="chat_configuration_changes.to_id",
        allow_none=False,
    )
    assert to_model is not None
    if to_model != request.model:
        raise HTTPException(
            status_code=400,
            detail={
                "error_code": "invalid_chat_configuration_change",
                "message": "The requested model change does not match the model applied by this turn.",
            },
        )


async def persist_applied_chat_configuration_changes_best_effort(
    *,
    request: BaseAgentRequest,
    conversation_id: str,
    message_id: str,
    target_agent: Any,
    persist_root_agent: bool,
    persist_model: bool,
    effective_model_id: str | None = None,
) -> None:
    """Persist timeline-only selector events without failing the chat turn."""
    try:
        root_change = _change_by_kind(request, "root_agent")
        if persist_root_agent and root_change is not None:
            previous_agent = await get_agent_by_id(root_change.from_id)
            display_name_overrides = await get_agent_display_name_overrides()
            await write_chat_configuration_change_event(
                conversation_id=conversation_id,
                message_id=message_id,
                kind="root_agent",
                from_id=root_change.from_id,
                to_id=root_change.to_id,
                from_display=_agent_display_name(previous_agent, display_name_overrides),
                to_display=_agent_display_name(target_agent, display_name_overrides),
                icon=target_agent.icon,
                icon_color=target_agent.config.icon_color,
            )

        if not persist_model:
            return
        model_change = _change_by_kind(request, "model")
        if model_change is None:
            return
        from_model = model_change.from_id
        to_model = effective_model_id or model_change.to_id
        from_spec = get_model_spec(from_model)
        to_spec = get_model_spec(to_model)
        await write_chat_configuration_change_event(
            conversation_id=conversation_id,
            message_id=message_id,
            kind="model",
            from_id=from_model,
            to_id=to_model,
            from_display=from_spec.name if from_spec else from_model,
            to_display=to_spec.name if to_spec else to_model,
            model_provider=extract_provider(to_model, default=None),
        )
    except Exception as exc:  # noqa: BLE001 - timeline provenance must not break the chat turn
        logger.warning(
            "Failed to persist chat configuration timeline event",
            event="chat.configuration_event_write_failed",
            data={
                "conversation_id": conversation_id,
                "message_id": message_id,
                "error": redact_value(str(exc)),
            },
            exc_info=True,
        )
