"""Turn-boundary validation and persistence for chat selector changes."""

from __future__ import annotations

from typing import Any, Literal

from agentflow_core.app.api_errors import ApiError, legacy_detail_message
from agentflow_core.app.conversations.chat_configuration_events import (
    chat_configuration_event_part_id,
    write_model_chat_configuration_change_event,
    write_root_agent_chat_configuration_change_event,
)
from agentflow_core.app.endpoints.shared import (
    BaseAgentRequest,
    ModelChatConfigurationChangeRequest,
    RootAgentChatConfigurationChangeRequest,
    get_agent_by_id,
    logger,
)
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.conversations.system_events import SystemEventStore
from agentflow_core.database.base import ConversationPartData
from agentflow_core.error_codes import ErrorCode
from agentflow_core.llm.model_registry import get_model_spec
from agentflow_core.llm.reasoning import (
    ReasoningConfig,
    reasoning_config_label,
    resolve_reasoning,
)
from agentflow_core.llm.utils import extract_provider
from agentflow_core.security.redaction import redact_value
from agentflow_core.settings.tenant_config_store import get_agent_display_name_overrides
from agentflow_core.utils.display_name import resolve_agent_display_name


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


def _applied_reasoning(request: BaseAgentRequest) -> ReasoningConfig:
    """The reasoning intent this turn actually applies, in either contract.

    A request that carries neither field is not a request without an intent:
    it applies the omitted intent, which is the only intent a model with no
    reasoning controls can be given. Reading that absence as "no target" made
    every selector change between two such models unrepresentable — the client
    has no effort to send, so it could never satisfy a check that demanded one.
    """
    if request.reasoning is not None:
        return request.reasoning
    return ReasoningConfig(mode="omitted")


def _invalid_chat_configuration_change(message: str) -> ApiError:
    error_detail = {"error_code": "invalid_chat_configuration_change", "message": message}
    return ApiError(
        400,
        ErrorCode.INVALID_CHAT_CONFIGURATION_CHANGE,
        legacy_detail_message(error_detail),
        error_detail,
        legacy_detail=error_detail,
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
        error_detail = {
            "error_code": "conversation_agent_missing",
            "message": "The existing conversation has no root agent to transition from.",
        }
        raise ApiError(
            409,
            ErrorCode.CONVERSATION_AGENT_MISSING,
            legacy_detail_message(error_detail),
            error_detail,
            legacy_detail=error_detail,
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
    applied_reasoning = _applied_reasoning(request)
    if request.model is None:
        raise _invalid_chat_configuration_change("A model configuration change requires the model this turn applies.")
    if model_change.to_id != request.model:
        raise _invalid_chat_configuration_change(
            "The requested model change does not match the model applied by this turn."
        )
    if model_change.resolved_to_reasoning != applied_reasoning:
        raise _invalid_chat_configuration_change(
            "The requested reasoning change does not match the reasoning applied by this turn."
        )
    from_spec = get_model_spec(model_change.from_id)
    try:
        resolve_reasoning(model_change.resolved_from_reasoning, from_spec)
    except ValueError as exc:
        raise _invalid_chat_configuration_change(
            "The source reasoning configuration is not supported by the source model."
        ) from exc

    to_spec = get_model_spec(request.model)
    if to_spec is None:
        raise _invalid_chat_configuration_change("The selected model is missing from the model catalog.")
    try:
        resolve_reasoning(applied_reasoning, to_spec)
    except ValueError as exc:
        raise _invalid_chat_configuration_change(
            f"reasoning {reasoning_config_label(applied_reasoning)!r} is not supported by model '{request.model}'."
        ) from exc


async def load_regenerated_root_agent_event_best_effort(
    *, source_user: ConversationPartData, target_agent_id: str
) -> ConversationPartData | None:
    """Capture the source turn's notice before regeneration replaces its rows."""
    try:
        event = await ConversationService.get_conversation_part(
            chat_configuration_event_part_id(source_user.id, "root_agent"),
            conversation_id=source_user.conversation_id,
        )
        if (
            event is not None
            and event.conversation_id == source_user.conversation_id
            and event.part_type == "system_event"
            and event.replaced_at is None
            and event.content is not None
            and event.seq >= source_user.seq
            and event.parent_call_id is None
            and event.extra_metadata.get("trigger_type") == "chat_configuration_changed"
            and event.extra_metadata.get("chat_change_kind") == "root_agent"
            and event.extra_metadata.get("chat_change_to_id") == target_agent_id
        ):
            return event
    except Exception as exc:  # noqa: BLE001 - notice recovery must not fail regeneration
        logger.warning(
            "Failed to load regenerated root-agent timeline event",
            event="chat.configuration_event_read_failed",
            data={"conversation_id": source_user.conversation_id, "error": redact_value(str(exc))},
            exc_info=True,
        )
    return None


async def persist_applied_chat_configuration_changes_best_effort(
    *,
    request: BaseAgentRequest,
    conversation_id: str,
    message_id: str,
    target_agent: Any,
    persist_root_agent: bool,
    persist_model: bool,
    regenerated_root_agent_event: ConversationPartData | None = None,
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
        elif regenerated_root_agent_event is not None and regenerated_root_agent_event.content is not None:
            # Keep the accepted historical wording/identity, but bind it to the
            # replacement user. A newly requested switch above supersedes it.
            await SystemEventStore.add_system_event_part(
                conversation_id=conversation_id,
                part_id=chat_configuration_event_part_id(message_id, "root_agent"),
                content=regenerated_root_agent_event.content,
                extra_metadata=dict(regenerated_root_agent_event.extra_metadata),
            )
    except Exception as exc:  # noqa: BLE001 - each notice is independently best effort
        logger.warning(
            "Failed to persist chat configuration timeline event",
            event="chat.configuration_event_write_failed",
            data=_configuration_event_failure_data(conversation_id, message_id, "root_agent", exc),
            exc_info=True,
        )

    try:
        if not persist_model:
            return
        model_change = _model_change(request)
        if model_change is None:
            return
        to_model = request.model
        if to_model is None:
            return
        applied_reasoning = _applied_reasoning(request)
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
            from_reasoning=model_change.resolved_from_reasoning,
            to_reasoning=applied_reasoning,
        )
    except Exception as exc:  # noqa: BLE001 - timeline provenance must not break the chat turn
        logger.warning(
            "Failed to persist chat configuration timeline event",
            event="chat.configuration_event_write_failed",
            data=_configuration_event_failure_data(conversation_id, message_id, "model", exc),
            exc_info=True,
        )


def _configuration_event_failure_data(
    conversation_id: str, message_id: str, change_kind: Literal["root_agent", "model"], exc: Exception
) -> dict[str, object]:
    return {
        "conversation_id": conversation_id,
        "message_id": message_id,
        "change_kind": change_kind,
        "error": redact_value(str(exc)),
    }
