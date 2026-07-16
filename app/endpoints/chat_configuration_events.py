"""Turn-boundary validation and persistence for chat selector changes."""

from __future__ import annotations

from typing import Any

from fastapi import HTTPException

from app.endpoints.shared import (
    BaseAgentRequest,
    ModelChatConfigurationChangeRequest,
    RootAgentChatConfigurationChangeRequest,
    get_agent_by_id,
    logger,
)
from framework.agents.display_name import resolve_agent_display_name
from framework.llm.model_registry import (
    get_model_spec,
)
from framework.llm.utils import extract_provider
from framework.security.redaction import redact_value
from framework.services.chat_configuration_events import (
    write_model_chat_configuration_change_event,
    write_root_agent_chat_configuration_change_event,
)
from framework.services.tenant_config_service import get_agent_display_name_overrides


def _model_change(request: BaseAgentRequest) -> ModelChatConfigurationChangeRequest | None:
    return next(
        (
            change
            for change in request.chat_configuration_changes or []
            if isinstance(change, ModelChatConfigurationChangeRequest)
        ),
        None,
    )


def _root_agent_change(request: BaseAgentRequest) -> RootAgentChatConfigurationChangeRequest | None:
    return next(
        (
            change
            for change in request.chat_configuration_changes or []
            if isinstance(change, RootAgentChatConfigurationChangeRequest)
        ),
        None,
    )


def _agent_display_name(agent: Any, overrides: dict[str, str]) -> str:
    return resolve_agent_display_name(
        name=agent.name,
        decorator_label=agent.config.label,
        tenant_override=overrides.get(agent.name),
    )


def _invalid_chat_configuration_change(message: str) -> HTTPException:
    return HTTPException(
        status_code=400,
        detail={
            "error_code": "invalid_chat_configuration_change",
            "message": message,
        },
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

    root_change = _root_agent_change(request)
    root_change_already_applied = bool(
        root_change is not None and previous_agent_id == target_agent_id and root_change.to_id == target_agent_id
    )
    if root_change is not None and not root_agent_switch_requested and not root_change_already_applied:
        raise _invalid_chat_configuration_change("The requested root-agent change was not applied by this turn.")
    if (
        root_change is not None
        and root_agent_switch_requested
        and (root_change.from_id != previous_agent_id or root_change.to_id != target_agent_id)
    ):
        raise _invalid_chat_configuration_change(
            "The requested root-agent change does not match the conversation transition."
        )

    model_change = _model_change(request)
    if model_change is None:
        return
    if request.model is None or request.reasoning_effort is None:
        raise _invalid_chat_configuration_change(
            "A model configuration change requires explicit model and reasoning-effort targets."
        )
    if model_change.to_id != request.model:
        raise _invalid_chat_configuration_change(
            "The requested model change does not match the model applied by this turn."
        )
    if model_change.to_reasoning_effort != request.reasoning_effort:
        raise _invalid_chat_configuration_change(
            "The requested reasoning-effort change does not match the effort applied by this turn."
        )
    from_spec = get_model_spec(model_change.from_id)
    if (
        from_spec is not None
        and from_spec.supported_reasoning_efforts is not None
        and model_change.from_reasoning_effort not in from_spec.supported_reasoning_efforts
    ):
        raise _invalid_chat_configuration_change("The source reasoning effort is not supported by the source model.")

    to_spec = get_model_spec(request.model)
    if to_spec is None:
        raise _invalid_chat_configuration_change("The selected model is missing from the model catalog.")
    if to_spec.supported_reasoning_efforts is None:
        if model_change.from_reasoning_effort != model_change.to_reasoning_effort:
            raise _invalid_chat_configuration_change(
                "A model without reasoning controls cannot apply a reasoning-effort change."
            )
    elif request.reasoning_effort not in to_spec.supported_reasoning_efforts:
        raise _invalid_chat_configuration_change(
            f"reasoning_effort='{request.reasoning_effort}' is not supported by model "
            f"'{request.model}'. Supported values: {to_spec.supported_reasoning_efforts}"
        )


async def persist_applied_chat_configuration_changes_best_effort(
    *,
    request: BaseAgentRequest,
    conversation_id: str,
    message_id: str,
    target_agent: Any,
    persist_root_agent: bool,
    persist_model: bool,
) -> None:
    """Persist timeline-only selector events without failing the chat turn."""
    try:
        root_change = _root_agent_change(request)
        if persist_root_agent and root_change is not None:
            previous_agent = await get_agent_by_id(root_change.from_id)
            display_name_overrides = await get_agent_display_name_overrides()
            await write_root_agent_chat_configuration_change_event(
                conversation_id=conversation_id,
                message_id=message_id,
                from_agent_id=root_change.from_id,
                to_agent_id=root_change.to_id,
                from_agent_display=_agent_display_name(previous_agent, display_name_overrides),
                to_agent_display=_agent_display_name(target_agent, display_name_overrides),
                icon=target_agent.icon,
                icon_color=target_agent.config.icon_color,
            )

        if not persist_model:
            return
        model_change = _model_change(request)
        if model_change is None:
            return
        to_model = request.model
        if to_model is None:
            return
        to_reasoning_effort = request.reasoning_effort
        if to_reasoning_effort is None:
            raise ValueError("validated model configuration changes require a reasoning-effort target")
        to_spec = get_model_spec(to_model)
        model_provider = extract_provider(to_model, default=None)
        from_model = model_change.from_id
        from_spec = get_model_spec(from_model)
        await write_model_chat_configuration_change_event(
            conversation_id=conversation_id,
            message_id=message_id,
            from_model_id=from_model,
            to_model_id=to_model,
            from_model_display=from_spec.name if from_spec else from_model,
            to_model_display=to_spec.name if to_spec else to_model,
            model_provider=model_provider,
            from_reasoning_effort=model_change.from_reasoning_effort,
            to_reasoning_effort=to_reasoning_effort,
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
