# pyright: reportArgumentType=false
"""
Agent start use case and execution lifecycle support.

Chat and direct runs share these admission, conversation and execution helpers.
"""

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
import contextlib
from dataclasses import dataclass
from datetime import datetime, timezone
import time
from typing import Any, NamedTuple
from uuid import uuid4

from fastapi import HTTPException
from fastapi.security import HTTPAuthorizationCredentials

from agentflow_core.agent_chat_error_classifier import (
    enrich_error_info,
)
from agentflow_core.agent_lab.conversations import is_agent_lab_candidate_conversation
from agentflow_core.agents.agent_factory import AgentFactory
from agentflow_core.agents.conversation_memory import (
    HistoryBudgetExceeded,
)
from agentflow_core.app import agent_lab_sessions
from agentflow_core.app.agent_run_callbacks import _register_completion_callback
from agentflow_core.app.agent_tool_preflight import (
    _prepare_tool_preflight,
    _request_needs_tool_validation,
    _tool_preflight_before_conversation_create,
    _ToolCatalogResolver,
    _ToolPreflightState,
)
from agentflow_core.app.api_errors import ApiError, legacy_detail_message
from agentflow_core.app.conversation_access import require_conversation_access
from agentflow_core.app.conversations.budget_warning_service import (
    BudgetWarningPreflight,
    project_completed_turn,
)
from agentflow_core.app.conversations.conversation_title_generation import (
    generate_title_background,
    log_title_generation_error,
    refresh_title_background,
)
from agentflow_core.app.conversations.failed_turn_retry import FailedTurnRetryRefused, accept_chat_turn
from agentflow_core.app.endpoints.cancellation import cancel_active_runs_for_conversation
from agentflow_core.app.endpoints.chat_preparation import (
    AdmittedChatInput,
    ChatRunPreparation,
    admit_agent_chat_input,
    admit_failed_chat_turn_retry,
    refresh_goal_mode_for_turn,
    validate_regenerate_target,
)
from agentflow_core.app.endpoints.chat_replay import (
    _agent_text_response_payload,
    _existing_chat_stream_event,
    _presented_artifacts_payload,
    _public_agent_text_response_payload,
    _workflow_run_record_payload,
    _workflow_updated_context_from_events,
)
from agentflow_core.app.endpoints.detached_stream import (
    consume_detached_chat_stream,
    start_detached_agent_events,
)
from agentflow_core.app.endpoints.failed_turn_retry import (
    failed_turn_retry_http_error,
)
from agentflow_core.app.endpoints.request_context import (
    resolve_request_tool_context_admin,
    set_resolved_request_tool_context as _set_resolved_request_tool_context,
)
from agentflow_core.app.endpoints.shared import (
    CONVERSATION_ACCESS_MANAGED_GRANT_SOURCES,
    CONVERSATION_ACCESS_SHARE_GRANT_SOURCE,
    CONVERSATION_ACCESS_VISIBILITY_GRANT_SOURCE,
    ERROR_CODE_ALREADY_PROCESSED,
    ERROR_CODE_DUPLICATE_IN_FLIGHT,
    ERROR_CODE_READ_ONLY_CONVERSATION,
    ERROR_CODE_ROOT_TURN_BUSY,
    ERROR_CODE_TURN_IN_FLIGHT,
    BaseAgentRequest,
    ConversationAccessPolicy,
    ConversationAccessShare,
    ToolCallRequest,
    _persist_error_assistant_message,
    _resolve_agent_db_id,
    conflict_error,
    conversation_access_policy_to_grants,
    get_agent_by_id,
    logger,
    require_conversation_agent_scope,
)
from agentflow_core.app.sse_admission import acquire_sse_slot_or_503
from agentflow_core.batch.client_request_cancellation import (
    ClientRequestAdmission,
    admit_client_request_root,
    begin_client_request_execution,
    record_client_request_producer_drained,
)
from agentflow_core.cancellation import OperationCancelled, await_with_cancellation, cancelled_outcome, deregister_call
from agentflow_core.chat_runs import agent_chat_runtime
from agentflow_core.config.settings import settings as config_settings
from agentflow_core.context.call_registration import register_call
from agentflow_core.context.tool_context import (
    ensure_request_cache,
    get_auth_principal,
    set_artifacts,
    set_is_tenant_admin,
    set_memory_policy,
    set_personalization,
    set_skills,
)
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.database.base import (
    AGENT_LAB_ORIGIN_TYPE,
    CONVERSATION_RUN_IN_FLIGHT_AGENT_STATUSES,
    EXPERIMENT_ORIGIN_TYPE,
    ConversationData,
    conversation_access_satisfies,
)
from agentflow_core.database.connection import tenant_write_scope
from agentflow_core.database.job_control.root_turn_authority import (
    RootTurnLease,
    check_current_root_turn,
    current_root_turn,
)
from agentflow_core.error_codes import ErrorCode
from agentflow_core.evals.reference import eval_environment_now
from agentflow_core.exceptions import FrameworkError
from agentflow_core.execution.request_lock import (
    CONVERSATION_TURN_LOCK_MESSAGE,
    RequestLockLease,
    try_acquire_request_lock,
)
from agentflow_core.execution.request_preparation import _extract_personalization
from agentflow_core.execution.root_turn import RootTurnBusy, hold_root_turn
from agentflow_core.execution.root_turn_authority import bind_root_turn, detached_root_turn
from agentflow_core.execution.runtime_context import RuntimeContext
from agentflow_core.execution.runtime_partition import current_runtime_scope_partition
from agentflow_core.execution.scoped_runtime import (
    effective_memory_policy,
    executable_is_enabled_by_runtime_decisions,
    runtime_resource_decisions,
)
from agentflow_core.execution_contract import TERMINAL_OUTCOME_INCOMPLETE
from agentflow_core.identity.display import authenticated_profile_observation, record_profiles
from agentflow_core.identity.principal import EVALUATION_SERVICE_IDENTITY, AuthenticatedPrincipal
from agentflow_core.memory.sleep_time import schedule_memory_creation
from agentflow_core.observability import runtime_events
from agentflow_core.observability.usage_context import set_agent_id, set_agent_name
from agentflow_core.security.redaction import redact_text, redact_value
from agentflow_core.settings.run_preferences import load_user_settings
from agentflow_core.streaming.agent_events import AgentDelivery, AgentEventStream
from agentflow_core.streaming.capacity import SseSlotLease
from agentflow_core.streaming.event_collection import collect_events_to_json
from agentflow_core.utils.async_tasks import fire_and_forget
from agentflow_core.utils.datetime_utils import as_utc_aware

# Import execution utilities directly
from agentflow_core.utils.kwargs_utils import (
    build_execution_kwargs,
)

# Create router with authentication required for all routes


_ROOT_TURN_WAIT_STATUS_PHASE = "conversation_follow_up_wait"
_ROOT_TURN_WAIT_STATUS = "Waiting for a background update on this conversation to finish..."
_ROOT_TURN_BUSY_RETRY_AFTER_SECONDS = 30
# Spelled out rather than taken from ``fastapi.status``: ``status`` is already a
# local name in several nested helpers here, and shadowing it would read as a
# bug at every one of them.


# Non-stream callers abandon the request at their HTTP client timeout (the
# api journey engine waits 300s). The dedup lock must cover that whole window
# so duplicate submissions are rejected while the caller is still waiting,
# but must not outlive it: a post-timeout retry has to fall through to the
# already-processed replay (``in_progress`` until the shielded run finishes)
# instead of a 409. Completion still releases the lock eagerly.
NON_STREAM_REQUEST_LOCK_TTL_SEC = 300


_DEFAULT_CONVERSATION_TITLE = "New Conversation"


MANUAL_COMPRESSION_PROGRESS_INTERVAL_SECONDS = 5.0


MANUAL_COMPRESSION_MAX_WAIT_SECONDS = 45.0


# Reserved lock-key segments for the dedup vocabulary. Real conversation and
# message ids are validated non-empty strings without these ``__agentflow_*__``
# shapes, so these sentinels cannot collide with a caller-supplied id.
# - ``_NEW_THREAD_LOCK_NAMESPACE`` slots into the conversation-id position so a
#   first-message retry (no conversation_id yet) is still deduped on its
#   message_id, instead of bypassing the lock and creating a second
#   conversation + double-billing. It is further qualified with the requesting
#   user's id and target agent (see ``_chat_request_lock_conversation_id``) so
#   two different users or agent targets in one tenant who reuse the same
#   client message_id don't collide.
# - ``_CONVERSATION_TURN_LOCK_MESSAGE`` slots into the message-id position to
#   key a conversation-scoped (message-id-independent) lock that serializes
#   turn submission on a single conversation.
_NEW_THREAD_LOCK_NAMESPACE = "__agentflow_new_thread__"


def _chat_request_lock_conversation_id(
    requested_conversation_id: str | None,
    *,
    user_id: str,
    agent_id: str,
) -> str:
    """Conversation segment for the per-turn dedup lock.

    Continuations key on their real conversation id plus target agent. The
    conversation id is globally unique, so no extra user segment is needed
    (and continuation access is authorized separately).

    First messages have no conversation id yet, so they key on the
    new-thread namespace. The namespace is qualified with the requesting
    user's id so two DIFFERENT users in the same tenant who happen to submit
    the same client-supplied ``message_id`` get independent locks. The target
    agent is included so an agent switch cannot reuse a lock acquired for a
    different execution target.
    """
    conversation_key = requested_conversation_id or f"{_NEW_THREAD_LOCK_NAMESPACE}:{user_id}"
    return f"{conversation_key}:agent:{agent_id}"


def _bind_authenticated_request_context(
    current_user: AuthenticatedPrincipal, credentials: HTTPAuthorizationCredentials | None
) -> None:
    _set_resolved_request_tool_context(current_user=current_user, credentials=credentials, is_tenant_admin=False)
    # Bind before spawning tasks so dependency and prompt reads share one request cache.
    ensure_request_cache()


async def _timed_request_dependency(name: str, operation: Awaitable[Any], timings_ms: dict[str, float] | None) -> Any:
    started = time.perf_counter()
    try:
        return await operation
    finally:
        if timings_ms is not None:
            timings_ms[name] = round((time.perf_counter() - started) * 1000.0, 1)


async def _load_authenticated_agent(
    current_user: AuthenticatedPrincipal, agent_id: str, timings_ms: dict[str, float] | None = None
) -> tuple[Any, bool]:
    agent, is_tenant_admin = await asyncio.gather(
        _timed_request_dependency("auth_agent_load", get_agent_by_id(agent_id), timings_ms),
        _timed_request_dependency(
            "auth_admin_resolution", resolve_request_tool_context_admin(current_user), timings_ms
        ),
    )
    if not agent.config.available:
        raise ApiError(409, ErrorCode.AGENT_UNAVAILABLE, f"Agent '{agent.name}' is not available in this workspace.")
    if not executable_is_enabled_by_runtime_decisions(
        runtime_resource_decisions(current_user), executable=agent, resource_name=agent.name
    ):
        raise ApiError(404, ErrorCode.AGENT_NOT_FOUND, f"Agent with ID '{agent_id}' not found")
    return agent, is_tenant_admin


async def init_authenticated_request(
    *,
    current_user: AuthenticatedPrincipal,
    credentials: HTTPAuthorizationCredentials | None,
    agent_id: str,
    timings_ms: dict[str, float] | None = None,
) -> tuple[dict[str, Any], Any]:
    """Bind request context and load settings required by a real chat turn."""
    _bind_authenticated_request_context(current_user, credentials)
    profile = None
    if current_user.name and not current_user.is_runtime_session:
        profile = authenticated_profile_observation(
            current_user,
            partition_key=current_runtime_scope_partition(),
            observed_at=datetime.now(timezone.utc),
        )
    if profile is None:
        user_settings, (agent, is_tenant_admin) = await asyncio.gather(
            _timed_request_dependency("auth_user_settings", load_user_settings(current_user.user_id), timings_ms),
            _load_authenticated_agent(current_user, agent_id, timings_ms),
        )
    else:
        # Resolve agent access before opening the write transaction. Do not hold a
        # tenant connection while authorization may itself wait for a connection.
        agent, is_tenant_admin = await _load_authenticated_agent(current_user, agent_id, timings_ms)
        async with tenant_write_scope(None) as session:
            user_settings = await _timed_request_dependency(
                "auth_user_settings", load_user_settings(current_user.user_id, session=session), timings_ms
            )
            await record_profiles(session, [profile])
    set_is_tenant_admin(is_tenant_admin)
    return user_settings, await agent.with_runtime_tool_catalog()


def apply_agent_defaults(
    request: Any,
    user_settings: dict[str, Any],
    agent: Any,
) -> None:
    """Apply the executing agent's defaults, bounded by user privacy settings."""
    request.memory_policy = effective_memory_policy(
        agent.config.memory_policy,
        request.memory_policy,
        get_auth_principal(),
        memory_enabled=user_settings["capabilities"]["memoryEnabled"],
        chat_search_enabled=user_settings["capabilities"]["chatSearchEnabled"],
    )


def build_runtime_kwargs(
    request: Any,
    *,
    user_id: str,
    show_reasoning: bool | None = None,
    include_llm_overrides: bool = False,
) -> dict[str, Any]:
    """Build execution kwargs for one authenticated request."""
    kwargs = build_execution_kwargs(
        request,
        include_llm_overrides=include_llm_overrides,
    )
    kwargs["user_id"] = user_id
    if show_reasoning is not None:
        kwargs["show_reasoning"] = show_reasoning

    return kwargs


def _conversation_origin_from_request(
    request: BaseAgentRequest | ToolCallRequest,
    *,
    default_origin_type: str,
    default_surface: str | None = None,
) -> tuple[str, str | None, dict[str, Any] | None]:
    """Build conversation origin fields from already-validated request data."""
    origin_type = default_origin_type if request.origin_type is None else request.origin_type
    origin_id = request.origin_id
    origin_metadata = {} if request.origin_metadata is None else dict(request.origin_metadata)
    if default_surface and "surface" not in origin_metadata:
        origin_metadata["surface"] = default_surface
    return origin_type, origin_id, origin_metadata or None


def _conversation_context_refs_from_request(
    request: BaseAgentRequest | ToolCallRequest,
) -> list[dict[str, Any]] | None:
    """Direct tool calls carry no context refs; agent requests may."""
    if isinstance(request, ToolCallRequest) or request.context_refs is None:
        return None
    return [dict(ref) for ref in request.context_refs]


def _conversation_creation_payload_from_request(
    request: BaseAgentRequest | ToolCallRequest,
    *,
    default_origin_type: str,
    default_surface: str | None = None,
    extra_metadata: dict[str, Any] | None = None,
    origin_override: tuple[str, str, dict[str, Any] | None] | None = None,
) -> tuple[dict[str, Any], str, str | None, dict[str, Any] | None, list[dict[str, Any]], list[dict[str, Any]] | None]:
    if origin_override is None:
        origin_type, origin_id, origin_metadata = _conversation_origin_from_request(
            request,
            default_origin_type=default_origin_type,
            default_surface=default_surface,
        )
    else:
        origin_type, origin_id, origin_metadata = origin_override
        origin_metadata = {} if origin_metadata is None else dict(origin_metadata)
        if default_surface and "surface" not in origin_metadata:
            origin_metadata["surface"] = default_surface
    metadata: dict[str, Any] = {
        "auto_created": True,
        "first_message_at": datetime.now(timezone.utc).isoformat(),
    }
    if extra_metadata:
        metadata.update(extra_metadata)
    access_grants = conversation_access_policy_to_grants(
        None if isinstance(request, ToolCallRequest) else request.conversation_access,
        tenant_grant_source=CONVERSATION_ACCESS_VISIBILITY_GRANT_SOURCE,
        share_grant_source=CONVERSATION_ACCESS_SHARE_GRANT_SOURCE,
    )
    return (
        metadata,
        origin_type,
        origin_id,
        origin_metadata,
        access_grants,
        _conversation_context_refs_from_request(request),
    )


def _managed_access_grant_sources_for_request(
    request: BaseAgentRequest | ToolCallRequest,
) -> frozenset[str] | None:
    """Direct tool calls carry no conversation access policy, so they manage no grant sources."""
    if isinstance(request, ToolCallRequest) or request.conversation_access is None:
        return None
    return CONVERSATION_ACCESS_MANAGED_GRANT_SOURCES


def _request_needs_conversation_turn_serialization(
    request: BaseAgentRequest,
    *,
    is_new_conversation: bool,
    origin_id: str | None,
) -> bool:
    """Whether this submit can race another writer for the resolved conversation."""
    if request.regenerate_after_user_part_id:
        return False
    return not is_new_conversation or origin_id is not None


def _conversation_needs_auto_title(conversation: ConversationData) -> bool:
    title = conversation.title
    if title is None:
        return True
    normalized = title.strip()
    return not normalized or normalized == _DEFAULT_CONVERSATION_TITLE


def _schedule_auto_title_if_needed(
    prepared_run: ChatRunPreparation,
    *,
    conversation: ConversationData,
    user_settings: dict[str, Any],
    is_regeneration: bool = False,
) -> None:
    if not prepared_run.should_auto_title:
        return
    # Title work outlives the turn, so it must not inherit the turn's root-turn authority.
    with detached_root_turn():
        if _conversation_needs_auto_title(conversation):
            fire_and_forget(
                generate_title_background(
                    conversation.id,
                    prepared_run.capability_query,
                    user_seq=prepared_run.user_seq,
                    budget_context=prepared_run.request_context.budget_context,
                ),
                description="generate conversation title",
                on_error=log_title_generation_error(conversation.id),
            )
        elif (
            not prepared_run.request_context.automated
            and not is_regeneration
            and "title_generation" in conversation.metadata
        ):
            fire_and_forget(
                refresh_title_background(
                    conversation.id,
                    user_seq=prepared_run.user_seq,
                    interval=user_settings["general"]["titleRegenerationInterval"],
                    budget_context=prepared_run.request_context.budget_context,
                ),
                description="refresh conversation title",
                on_error=log_title_generation_error(conversation.id),
            )


class ConversationResolveResult(NamedTuple):
    was_created: bool
    conversation: ConversationData


def _conversation_allows_root_agent_switch(
    conversation: ConversationData,
    *,
    allow_root_agent_switch: bool,
) -> bool:
    """Allow switching for interactive user/embedded chats.

    Other origins remain pinned to their stored agent through the normal scope check.
    """
    return allow_root_agent_switch and conversation.origin_type in ("user_chat", "embedded_chat")


async def _require_existing_origin_conversation_access(
    conversation: ConversationData,
    *,
    current_user: AuthenticatedPrincipal,
    agent_id: str,
    allow_root_agent_switch: bool = False,
) -> None:
    await require_conversation_access(
        conversation.id,
        current_user.user_id,
        required_access_level="editor",
    )
    if not _conversation_allows_root_agent_switch(
        conversation,
        allow_root_agent_switch=allow_root_agent_switch,
    ):
        require_conversation_agent_scope(conversation, agent_id)
    if is_agent_lab_candidate_conversation(conversation):
        await agent_lab_sessions.require_writable_agent_lab_conversation(conversation)


async def _sync_existing_origin_conversation(
    conversation: ConversationData,
    *,
    access_grants: list[dict[str, Any]] | None,
    context_refs: list[dict[str, Any]] | None,
    managed_access_grant_sources: frozenset[str] | None,
) -> None:
    if managed_access_grant_sources:
        await ConversationService.sync_managed_access_grants(
            conversation_id=conversation.id,
            access_grants=access_grants,
            managed_sources=managed_access_grant_sources,
        )
    if context_refs is not None:
        await ConversationService.sync_context_refs(
            conversation_id=conversation.id,
            context_refs=context_refs,
        )


async def _resolve_origin_conversation_before_sync(
    *,
    current_user: AuthenticatedPrincipal,
    owner_user_id: str,
    agent_id: str,
    title: str,
    metadata: dict[str, Any] | None,
    origin_type: str,
    origin_id: str,
    origin_metadata: dict[str, Any] | None,
    access_grants: list[dict[str, Any]] | None,
    context_refs: list[dict[str, Any]] | None,
    allow_root_agent_switch: bool = False,
    before_origin_create: Callable[[], Awaitable[None]] | None = None,
) -> ConversationResolveResult:
    """Resolve an origin row without mutating an existing conversation before staged sync."""
    if origin_type == AGENT_LAB_ORIGIN_TYPE:
        raise ApiError(
            400, ErrorCode.AGENT_LAB_CREATION_REQUIRED, "Agent Lab conversations must be created through Agent Lab"
        )
    existing = await ConversationService.find_conversation_by_origin(
        owner_user_id=owner_user_id,
        origin_type=origin_type,
        origin_id=origin_id,
    )
    if existing is not None:
        await _require_existing_origin_conversation_access(
            existing,
            current_user=current_user,
            agent_id=agent_id,
            allow_root_agent_switch=allow_root_agent_switch,
        )
        return ConversationResolveResult(was_created=False, conversation=existing)

    if before_origin_create is not None:
        await before_origin_create()
    conversation, was_created = await ConversationService.get_or_create_conversation_by_origin(
        owner_user_id=owner_user_id,
        origin_type=origin_type,
        origin_id=origin_id,
        title=title,
        agent_id=agent_id,
        metadata=metadata,
        origin_metadata=origin_metadata,
        access_grants=access_grants,
        context_refs=context_refs,
    )
    if not was_created:
        await _require_existing_origin_conversation_access(
            conversation,
            current_user=current_user,
            agent_id=agent_id,
            allow_root_agent_switch=allow_root_agent_switch,
        )
    return ConversationResolveResult(was_created=was_created, conversation=conversation)


async def resolve_or_create_conversation(
    *,
    requested_conversation_id: str | None,
    current_user: AuthenticatedPrincipal,
    agent_id: str,
    title: str = "New Conversation",
    metadata: dict[str, Any] | None = None,
    origin_type: str,
    origin_id: str | None = None,
    origin_metadata: dict[str, Any] | None = None,
    access_grants: list[dict[str, Any]] | None = None,
    context_refs: list[dict[str, Any]] | None = None,
    managed_access_grant_sources: frozenset[str] | None = None,
    allow_root_agent_switch: bool = False,
    experiment_id: str | None = None,
) -> ConversationResolveResult:
    """Resolve a conversation handle for a request, creating it when absent.

    Continuations require editor access because this path appends a new turn.
    Only the internal runner may continue an experiment belonging to its trusted experiment_id.
    """
    if requested_conversation_id is not None:
        existing = await ConversationService.get_conversation(
            requested_conversation_id,
            user_id=current_user.user_id,
        )
        if existing is None or not conversation_access_satisfies(existing.access_level, "editor"):
            raise ApiError(
                404, ErrorCode.CONVERSATION_NOT_FOUND, f"Conversation {requested_conversation_id} not found."
            )
        if not _conversation_allows_root_agent_switch(
            existing,
            allow_root_agent_switch=allow_root_agent_switch,
        ):
            require_conversation_agent_scope(existing, agent_id)
        if existing.origin_type == EXPERIMENT_ORIGIN_TYPE and (
            experiment_id is None or existing.origin_id != experiment_id
        ):
            raise conflict_error(
                error_code=ERROR_CODE_READ_ONLY_CONVERSATION,
                message=f"Conversation {requested_conversation_id} is read-only.",
                extra={"conversation_id": requested_conversation_id},
            )
        requested_agent_lab_origin = origin_type == AGENT_LAB_ORIGIN_TYPE
        existing_agent_lab_origin = existing.origin_type == AGENT_LAB_ORIGIN_TYPE
        if (requested_agent_lab_origin or existing_agent_lab_origin) and not is_agent_lab_candidate_conversation(
            existing
        ):
            raise ApiError(
                400,
                ErrorCode.AGENT_LAB_CANDIDATE_CHAT_REQUIRED,
                f"Conversation {requested_conversation_id} is not an Agent Lab candidate conversation.",
            )
        if is_agent_lab_candidate_conversation(existing):
            await agent_lab_sessions.require_writable_agent_lab_conversation(existing)
        return ConversationResolveResult(was_created=False, conversation=existing)

    if origin_type == AGENT_LAB_ORIGIN_TYPE:
        raise ApiError(
            400, ErrorCode.AGENT_LAB_CREATION_REQUIRED, "Agent Lab conversations must be created through Agent Lab"
        )

    if origin_id is not None:
        conv, was_created = await ConversationService.get_or_create_conversation_by_origin(
            owner_user_id=current_user.user_id,
            origin_type=origin_type,
            origin_id=origin_id,
            title=title,
            agent_id=agent_id,
            metadata=metadata,
            origin_metadata=origin_metadata,
            access_grants=access_grants,
            context_refs=context_refs,
        )
        if not was_created:
            await _require_existing_origin_conversation_access(
                conv,
                current_user=current_user,
                agent_id=agent_id,
                allow_root_agent_switch=allow_root_agent_switch,
            )
            await _sync_existing_origin_conversation(
                conv,
                access_grants=access_grants,
                context_refs=context_refs,
                managed_access_grant_sources=managed_access_grant_sources,
            )
        return ConversationResolveResult(was_created=was_created, conversation=conv)

    conv = await ConversationService.create_conversation(
        owner_user_id=current_user.user_id,
        title=title,
        agent_id=agent_id,
        metadata=metadata,
        origin_type=origin_type,
        origin_id=origin_id,
        origin_metadata=origin_metadata,
        access_grants=access_grants,
        context_refs=context_refs,
    )
    return ConversationResolveResult(was_created=True, conversation=conv)


async def _switch_conversation_agent_for_turn(
    conversation: ConversationData,
    *,
    agent_id: str,
    agent_name: str,
) -> ConversationData:
    """Persist the root agent selected for the next user-chat turn."""
    if AgentFactory.inherits_parent_tools(agent_name):
        error_detail = {
            "error_code": "agent_not_chat_root",
            "message": f"Agent {agent_name} cannot be selected as a chat root.",
        }
        raise ApiError(
            400,
            ErrorCode.AGENT_NOT_CHAT_ROOT,
            legacy_detail_message(error_detail),
            error_detail,
            legacy_detail=error_detail,
        )
    if conversation.agent_id == agent_id:
        return conversation

    updated = await ConversationService.update_conversation(
        conversation.id,
        agent_id=agent_id,
    )
    if updated is None:
        raise ApiError(404, ErrorCode.CONVERSATION_NOT_FOUND, f"Conversation {conversation.id} not found.")
    return updated


async def _chat_response_payload(
    *,
    events: list[dict[str, Any]],
    conversation_id: str,
    message_id: str,
    root_call_id: str | None,
    run_status: str,
    error_info: dict[str, Any] | None,
    origin_metadata: dict[str, Any] | None = None,
    budget_warning_preflight: BudgetWarningPreflight | None = None,
    tenant_id: str | None = None,
    user_id: str | None = None,
) -> dict[str, Any]:
    assistant_payload = await _agent_text_response_payload(conversation_id, root_call_id, error_info=error_info)
    artifacts_payload = await _presented_artifacts_payload(
        conversation_id,
        assistant_payload.get("assistant_message"),
    )
    response = {
        "success": True,
        "events": events,
        "conversation_id": conversation_id,
        "message_id": message_id,
        "run_status": run_status,
        "error": error_info or None,
        **agent_chat_runtime.terminal_error_response_flags(error_info),
        **_public_agent_text_response_payload(assistant_payload),
        **artifacts_payload,
        **await _workflow_run_record_payload(conversation_id, origin_metadata),
    }
    if run_status == "completed" and root_call_id is not None and tenant_id and user_id:
        budget_warning = await project_completed_turn(
            tenant_id=tenant_id,
            user_id=user_id,
            conversation_id=conversation_id,
            root_call_id=root_call_id,
            preflight=budget_warning_preflight,
        )
        if budget_warning is not None:
            response["budget_warning"] = budget_warning
    updated_context = _workflow_updated_context_from_events(
        events=events,
        origin_metadata=origin_metadata,
        assistant_payload=assistant_payload,
        run_status=run_status,
    )
    if updated_context:
        response["updatedContext"] = updated_context
    return response


async def _active_conversation_run(conversation_id: str) -> Any | None:
    """Return the newest in-flight run on the conversation, or ``None``.

    ``list_runs`` returns newest-first, so the first in-flight row is the run
    a concurrent second submit must attach to or wait out.
    """
    runs = await ConversationService.list_runs(
        conversation_id,
        statuses=tuple(CONVERSATION_RUN_IN_FLIGHT_AGENT_STATUSES),
        limit=1,
    )
    return runs[0] if runs else None


async def guard_conversation_turn_serialization(
    *,
    lifecycle: "_ExecutionLifecycle",
    current_user: AuthenticatedPrincipal,
    conversation_id: str,
    lock_ttl_sec: int,
) -> None:
    """Coordinate admission with timeline truncation and reject active work early.

    The conversation-scoped Redis key also protects DELETE's cancel/truncate
    span. Keep it until the accepted run commits, then release it explicitly.
    Distinct message IDs have independent request-idempotency keys, so they
    still contend here. A busy preflight returns ``duplicate_in_flight``;
    an existing durable run returns ``turn_in_flight``.

    Redis is not the chat admission correctness fence: ``accept_chat_turn``
    locks the conversation row, checks active runs and inserts the accepted
    run in one PostgreSQL transaction. Losing this preflight lease cannot
    admit two chat turns. The root-turn lease separately owns generated writes.

    This guard is skipped for regenerate, which intentionally supersedes any
    in-flight run (it cancels them before cascading), and for non-origin fresh
    conversations. Origin-keyed creators serialize because a unique-key race
    can resolve multiple nominally new requests onto the same conversation.
    """
    lease = await try_acquire_request_lock(
        tenant_id=current_user.tenant_name,
        conversation_id=conversation_id,
        message_id=CONVERSATION_TURN_LOCK_MESSAGE,
        ttl_sec=lock_ttl_sec,
    )
    if lease is None:
        raise conflict_error(
            error_code=ERROR_CODE_DUPLICATE_IN_FLIGHT,
            message=(
                "Another turn is being submitted on this conversation. Retry once it is accepted, "
                "or attach to the conversation stream."
            ),
            extra={"conversation_id": conversation_id},
        )
    lifecycle.conversation_turn_lock_lease = lease

    active_run = await _active_conversation_run(conversation_id)
    if active_run is not None and await ConversationService.reap_orphaned_run(active_run) is not None:
        # Admission precedes root-turn acquisition, so a dead owner's run must
        # not wait for a later takeover to stop blocking new input.
        active_run = await _active_conversation_run(conversation_id)
    if active_run is not None:
        await lifecycle.release_conversation_turn_lock()
        raise conflict_error(
            error_code=ERROR_CODE_TURN_IN_FLIGHT,
            message=(
                "A turn is already in flight on this conversation. Attach to its recovery stream "
                "or cancel it before sending another message."
            ),
            extra={
                "conversation_id": conversation_id,
                "run_id": active_run.id,
                "root_call_id": active_run.root_call_id,
            },
        )


async def _existing_chat_stream_events(existing_response: dict[str, Any]) -> AsyncIterator[dict[str, Any]]:
    yield _existing_chat_stream_event(existing_response)


def _is_duplicate_user_message_error(exc: HTTPException) -> bool:
    """Identify the duplicate-part error emitted when a retry loses the DB insert race."""
    return isinstance(exc, ApiError) and exc.status_code == 409 and exc.code == ERROR_CODE_ALREADY_PROCESSED


async def _existing_chat_turn_response(
    *,
    existing_response: dict[str, Any],
    stream: bool,
    lock_lease: RequestLockLease | None,
    sse_lease: SseSlotLease | None,
    delivery: AgentDelivery | None = None,
) -> Any:
    try:
        # The turn already ran; free the dedup slot now so a fast-follow retry
        # replays the persisted turn instead of waiting out the TTL.
        if lock_lease is not None:
            await lock_lease.release()
        if stream:
            events = AgentEventStream(_existing_chat_stream_events(existing_response), lease=sse_lease)
            return delivery(events) if delivery is not None else events
        return existing_response
    except BaseException:
        if sse_lease is not None:
            sse_lease.release()
        raise


async def _existing_chat_turn_lifecycle_response(
    *,
    lifecycle: "_ExecutionLifecycle",
    existing_response: dict[str, Any],
    stream: bool,
    delivery: AgentDelivery | None = None,
) -> Any:
    """Move the lifecycle's exact SSE lease into a persisted-turn replay response."""
    return await _existing_chat_turn_response(
        delivery=delivery,
        existing_response=existing_response,
        stream=stream,
        lock_lease=lifecycle.lock_lease,
        sse_lease=lifecycle.take_sse_lease(),
    )


def _http_exception_message(http_exc: HTTPException | ApiError) -> str:
    if isinstance(http_exc, ApiError):
        return http_exc.message
    if http_exc.detail is None:
        return str(http_exc)
    return str(http_exc.detail)


def _history_budget_error_detail(exc: HistoryBudgetExceeded) -> str:
    return (
        f"Context too large to recover: most recent message is "
        f"{exc.message_tokens} tokens, exceeds the model's per-message "
        f"budget of {exc.budget_tokens}."
    )


def _error_info(exc: Exception, request_id: str | None) -> dict[str, Any]:
    """Build an enriched error-info payload for any handled exception type.

    Dispatch on the exception class so the status-code and message
    derivation that each variant needs lives in one place: ``HTTPException`` and ``ApiError``
    pin their own status code, ``HistoryBudgetExceeded`` surfaces as a 413
    with a recoverable-context message, ``FrameworkError`` carries its own
    redacted error info, and any other exception reports its redacted
    type/message.
    """
    if isinstance(exc, HTTPException | ApiError):
        return enrich_error_info(
            {
                "error_type": redact_text(type(exc).__name__, max_chars=256),
                "error_message": redact_text(_http_exception_message(exc)),
            },
            exc=exc,
            status_code=exc.status_code,
            request_id=request_id,
            prefer_status_code=True,
        )
    if isinstance(exc, HistoryBudgetExceeded):
        return enrich_error_info(
            {"error_type": "HistoryBudgetExceeded", "error_message": _history_budget_error_detail(exc)},
            exc=exc,
            status_code=413,
            request_id=request_id,
        )
    if isinstance(exc, FrameworkError):
        return enrich_error_info(redact_value(exc.to_error_info().model_dump()), exc=exc, request_id=request_id)
    return enrich_error_info(
        {
            "error_type": redact_text(type(exc).__name__, max_chars=256),
            "error_message": redact_text(str(exc)),
        },
        exc=exc,
        request_id=request_id,
    )


@dataclass
class _ExecutionLifecycle:
    tenant_name: str
    handed_off: bool = False
    lock_lease: RequestLockLease | None = None
    # Conversation-turn serialization lock (item: per-conversation turn
    # serialization). Keyed on the conversation, NOT the message_id, so two
    # concurrent submits with different message_ids to the same conversation
    # cannot both pass the in-flight-run check. Held only until the run row
    # exists — once it does, the in-flight-run query gates later submits — so
    # it is released eagerly after run creation, not at request end.
    conversation_turn_lock_lease: RequestLockLease | None = None
    run_id: str | None = None
    run_finalized: bool = False
    sse_lease: SseSlotLease | None = None
    runtime_call_id: str | None = None
    # The turn's cancellation handle and root-turn lease. Whoever owns the run's
    # finalization closes it, after finalizing.
    execution_resources: contextlib.AsyncExitStack | None = None

    def hand_off(self) -> None:
        self.handed_off = True

    def take_sse_lease(self) -> SseSlotLease | None:
        lease = self.sse_lease
        self.sse_lease = None
        return lease

    def release_sse_lease(self) -> None:
        lease = self.take_sse_lease()
        if lease is not None:
            lease.release()

    async def release_conversation_turn_lock(self) -> None:
        """Drop the conversation-turn lock once the run row exists (or on failure).

        Idempotent and unconditional: the conversation-turn lock guards only
        the check-then-create window. It must be freed regardless of
        ``handed_off`` (the streaming path hands off the per-turn lock to the
        detached task but still needs the conversation lock gone as soon as the
        run row lands) and even on error before run creation, otherwise the next
        legitimate turn waits out the TTL.
        """
        if self.conversation_turn_lock_lease is None:
            return
        lease = self.conversation_turn_lock_lease
        self.conversation_turn_lock_lease = None
        try:
            await lease.release()
        except Exception:  # noqa: BLE001 — cleanup must never mask the turn outcome
            runtime_events.log_chat_turn_lock_release_failed(logger, lease.conversation_id, exc_info=True)

    async def release_lock_if_unhanded(self) -> None:
        try:
            await self.release_conversation_turn_lock()
        finally:
            # After handoff the detached consumer / shielded task owns the lease
            # and releases it once execution finishes — releasing here would free
            # the dedup slot out from under the still-running turn.
            if not self.handed_off:
                try:
                    if self.execution_resources is not None:
                        await self.execution_resources.aclose()
                finally:
                    if self.lock_lease is not None:
                        await self.lock_lease.release()

    async def fail(self, *, status: str, error_info: dict[str, Any] | None = None) -> None:
        self.release_sse_lease()
        if not self.handed_off and self.run_id and not self.run_finalized:
            await agent_chat_runtime.settle_conversation_run(
                run_id=self.run_id,
                status=status,
                error_info=error_info,
            )
            self.run_finalized = True


async def _fail_unhanded_chat_turn(
    lifecycle: _ExecutionLifecycle,
    *,
    status: str,
    error_info: dict[str, Any] | None,
    error_conversation_id: str | None = None,
    error_type: str | None = None,
    error_message: str | None = None,
) -> None:
    """Settle a chat failure before hand-off, then release its root-turn lease.

    An owned turn writes its error before sealing its run. A request that never
    acquired ownership records its failure on the run without generating text.
    The SSE slot and conversation-turn lock are freed first and
    the remaining guards in ``finally``, so cancellation during persistence
    strands no capacity.
    """
    try:
        lifecycle.release_sse_lease()
        await lifecycle.release_conversation_turn_lock()
        try:
            lease = current_root_turn()
            if (
                lease is not None
                and lease.run_id is not None
                and lease.run_id == lifecycle.run_id
                and error_conversation_id
                and error_type is not None
                and error_message is not None
                and not lifecycle.handed_off
            ):
                await _persist_error_assistant_message(
                    error_conversation_id,
                    error_type=error_type,
                    error_message=error_message,
                    error_info=error_info,
                    root_call_id=lifecycle.runtime_call_id,
                )
        finally:
            await lifecycle.fail(status=status, error_info=error_info)
    finally:
        await lifecycle.release_lock_if_unhanded()


def _stage_existing_origin_sync(
    resolve_result: ConversationResolveResult,
    *,
    state: _ToolPreflightState,
) -> bool:
    if resolve_result.was_created:
        return False
    # A unique-key race may replace the fresh miss with an existing,
    # goal-bearing row. Reload exact state after replay + serialization.
    state.prepared_active_goal = None
    state.approval_policy_context = None
    return True


async def complete_tool_preflight_and_origin_sync(
    conversation: ConversationData,
    *,
    state: _ToolPreflightState,
    tool_catalog: _ToolCatalogResolver,
    request: BaseAgentRequest,
    current_user: AuthenticatedPrincipal,
    surface: str,
    origin_sync_pending: bool,
    access_grants: list[dict[str, Any]] | None,
    context_refs: list[dict[str, Any]] | None,
    managed_access_grant_sources: frozenset[str] | None,
) -> None:
    if state.prepared_active_goal is None and _request_needs_tool_validation(request):
        await _prepare_tool_preflight(
            conversation,
            state=state,
            tool_catalog=tool_catalog,
            request=request,
            current_user=current_user,
            surface=surface,
        )
    if origin_sync_pending:
        await _sync_existing_origin_conversation(
            conversation,
            access_grants=access_grants,
            context_refs=context_refs,
            managed_access_grant_sources=managed_access_grant_sources,
        )


async def _acquire_request_lock_and_slot(
    *,
    current_user: AuthenticatedPrincipal,
    stream: bool,
    lock_conversation_id: str | None,
    lock_message_id: str | None,
    lock_ttl_sec: int,
    duplicate_detail: str,
    duplicate_error_code: str | None = None,
) -> _ExecutionLifecycle:
    lifecycle = _ExecutionLifecycle(tenant_name=current_user.tenant_name)
    lock_requested = lock_conversation_id is not None and lock_message_id is not None

    # Both children register what they took on ``lifecycle`` *before* returning.
    # That is what makes the cancellation unwind below possible: if the gather
    # is cancelled after a child has completed its Redis round trip, the awaited
    # value never reaches this frame, so the lifecycle is the only remaining
    # handle on the acquisition.
    async def _acquire_lock() -> bool:
        if not lock_requested:
            return True
        lifecycle.lock_lease = await try_acquire_request_lock(
            tenant_id=current_user.tenant_name,
            conversation_id=lock_conversation_id,
            message_id=lock_message_id,
            ttl_sec=lock_ttl_sec,
        )
        return lifecycle.lock_lease is not None

    async def _acquire_slot() -> None:
        if not stream:
            return
        lifecycle.sse_lease = await acquire_sse_slot_or_503(
            tenant_id=current_user.tenant_name,
            user_id=current_user.user_id,
        )

    # Two independent Redis admissions. Serializing them cost one extra round
    # trip on every streaming turn, so take both at once and unwind whichever
    # one landed when the other refuses. Lock refusal keeps precedence: the
    # duplicate-submit answer is the one the client acted on before.
    try:
        acquired, slot_outcome = await asyncio.gather(_acquire_lock(), _acquire_slot(), return_exceptions=True)
    except BaseException:
        # ``return_exceptions=True`` handles the children's own failures; this
        # catches cancellation of the *gather*, where a disconnecting client
        # would otherwise strand a held lock and a consumed SSE slot until their
        # TTLs expired.
        lifecycle.release_sse_lease()
        await lifecycle.release_lock_if_unhanded()
        raise

    if isinstance(acquired, BaseException) or not acquired:
        lifecycle.release_sse_lease()
        if isinstance(acquired, BaseException):
            raise acquired
        if isinstance(slot_outcome, BaseException):
            logger.warning(
                f"Discarding SSE slot error behind a duplicate-submit refusal: {slot_outcome}",
                event="execution.slot_error_discarded",
                data={"tenant": current_user.tenant_name, "error": str(slot_outcome)},
            )
        if duplicate_error_code is not None:
            raise conflict_error(error_code=duplicate_error_code, message=duplicate_detail)
        raise ApiError(409, ErrorCode.DUPLICATE_IN_FLIGHT, duplicate_detail)

    if isinstance(slot_outcome, BaseException):
        await lifecycle.release_lock_if_unhanded()
        raise slot_outcome
    return lifecycle


async def _finish_conversation_run_from_events(
    *,
    events: list[Any],
    conversation_id: str,
    user_id: str,
    agent_id: str | None,
    run_id: str | None,
    root_call_id: str,
    persist_error_on_failure: bool = False,
) -> tuple[str, dict[str, Any] | None]:
    final_status, error_info = agent_chat_runtime.derive_run_status_from_events(events, root_call_id=root_call_id)
    try:
        if final_status == "failed" and persist_error_on_failure:
            failure_info = error_info or {
                "error_type": "ExecutionError",
                "error_message": "Agent run failed.",
                "root_call_id": root_call_id,
            }
            await _persist_error_assistant_message(
                conversation_id,
                error_type=failure_info.get("error_type") or "ExecutionError",
                error_message=failure_info.get("error_message") or "Agent run failed.",
                error_info=failure_info,
                root_call_id=root_call_id,
            )
    finally:
        settlement_failure = await agent_chat_runtime.settle_conversation_run(
            run_id=run_id,
            status=final_status,
            error_info=error_info,
        )
    if settlement_failure is not None:
        final_status, error_info = "failed", settlement_failure
    return final_status, error_info


def _reject_response_variants_without_stream(request: BaseAgentRequest) -> None:
    """Compare variants require SSE.

    The non-stream response shape carries exactly one assistant answer, so there
    is nowhere to put variants 2..N. Reject rather than silently running (and
    billing) every variant and returning one.
    """
    if request.response_variants is not None and not request.stream:
        raise ApiError(422, ErrorCode.VARIANTS_REQUIRE_STREAMING, "response_variants requires stream=true.")


async def _serialized_chat_run(
    *,
    conversation_id: str,
    event_generator: AsyncIterator[Any],
    turn_lease: RootTurnLease,
    request_context: RuntimeContext | None = None,
) -> AsyncIterator[Any]:
    """Consume a /chat run under the root-turn lease its turn already holds.

    Binding here makes the consuming task the lease owner, so authority loss
    cancels the task actually running the agent. Every event is checked against
    the lease before it is delivered.
    """
    with bind_root_turn(turn_lease):
        async with contextlib.aclosing(event_generator) as guarded:
            if request_context is not None and request_context.goal_mode_active:
                await refresh_goal_mode_for_turn(
                    request_context,
                    conversation_id=conversation_id,
                )
            async for event in guarded:
                check_current_root_turn()
                yield event


async def _settle_regenerated_turn(
    request: BaseAgentRequest,
    *,
    conversation_id: str,
    is_new_conversation: bool,
    current_user: AuthenticatedPrincipal,
) -> None:
    """Settle the turn a regenerate supersedes before the new turn waits for root-turn ownership."""
    if request.regenerate_after_user_part_id is None:
        return
    await validate_regenerate_target(
        request.regenerate_after_user_part_id,
        conversation_id=conversation_id,
        is_new_conversation=is_new_conversation,
    )
    await cancel_active_runs_for_conversation(
        conversation_id,
        tenant=current_user.tenant_name,
        user_id=current_user.user_id,
        require_settled=True,
    )


@dataclass(slots=True)
class _ChatTurnState:
    """What a chat turn has made durable so far, for its failure paths."""

    input_persisted: bool = False
    run_id: str | None = None
    completion_callback_registered: bool = False


async def _register_owned_chat_root(
    *,
    resources: contextlib.AsyncExitStack,
    request: BaseAgentRequest,
    current_user: AuthenticatedPrincipal,
    conversation_id: str,
    root_call_id: str,
    agent_id: str,
) -> tuple[asyncio.Event, ClientRequestAdmission | None]:
    """Register the actual producer; opted-in drain closes after its root resources."""
    admission = None
    if request.durable_cancellation:
        if not config_settings.REDIS_URL:
            raise ApiError(
                503,
                ErrorCode.CANCELLATION_VISIBILITY_UNAVAILABLE,
                "Durable cancellation activity visibility is unavailable.",
            )
        # The request validator requires the exact caller correlation in this
        # mode; it remains unrelated to the server-generated execution handle.
        assert request.call_id is not None
        assert request.durable_cancellation_scope_id is not None
        try:
            admission = await admit_client_request_root(
                client_call_id=request.call_id,
                scope_id=request.durable_cancellation_scope_id,
                conversation_id=conversation_id,
                root_call_id=root_call_id,
                agent_id=agent_id,
            )
        except PermissionError as exc:
            raise ApiError(
                404, ErrorCode.CONVERSATION_NOT_FOUND, "Conversation was not found in the selected scope."
            ) from exc
        resources.push_async_callback(record_client_request_producer_drained, admission)
        token = await register_call(
            root_call_id,
            tenant=current_user.tenant_name,
            user_id=current_user.user_id,
            require_distributed=True,
        )
    else:
        token = await register_call(root_call_id, tenant=current_user.tenant_name, user_id=current_user.user_id)
    resources.push_async_callback(deregister_call, root_call_id)
    if admission is not None and token.is_set():
        if cancelled_outcome(token) == TERMINAL_OUTCOME_INCOMPLETE:
            raise ApiError(
                503,
                ErrorCode.CANCELLATION_REGISTRATION_FAILED,
                "Durable cancellation activity registration is unavailable.",
            )
        raise OperationCancelled(root_call_id, cancellation_token=token)
    return token, admission


async def reload_chat_conversation_for_turn(
    conversation_id: str,
    *,
    current_user: AuthenticatedPrincipal,
    agent_id: str,
) -> ConversationData:
    """Read mutable history checkpoints only after acquiring root-turn ownership."""
    conversation = await ConversationService.get_conversation(conversation_id, user_id=current_user.user_id)
    if conversation is None or not conversation_access_satisfies(conversation.access_level, "editor"):
        raise ApiError(404, ErrorCode.CONVERSATION_NOT_FOUND, f"Conversation {conversation_id} not found.")
    require_conversation_agent_scope(conversation, agent_id)
    return conversation


async def _admit_and_prepare_chat_turn(
    *,
    state: _ChatTurnState,
    resources: contextlib.AsyncExitStack,
    lifecycle: _ExecutionLifecycle,
    request: BaseAgentRequest,
    current_user: AuthenticatedPrincipal,
    agent: Any,
    agent_db_id: str,
    conversation: ConversationData,
    is_new_conversation: bool,
    message_id: str,
    root_call_id: str,
    origin_type: str,
    eval_environment: str | None,
    accepted_request: dict[str, Any],
    prepare: Callable[[ConversationData, AdmittedChatInput], Awaitable[ChatRunPreparation]],
    on_wait: Callable[[], Awaitable[None]] | None = None,
    on_accepted: Callable[[str], Awaitable[None]] | None = None,
) -> tuple[ChatRunPreparation, RootTurnLease, asyncio.Event]:
    """Commit acceptance, admit input, take root-turn ownership, then prepare.

    Acceptance survives failures before input insertion. Input is durable before
    root-turn waiting; cancellation settles only this invocation's run. The
    turn's cancellation handle, lease and binding live on ``resources``, which
    the run's finalizer closes after settling it.
    """
    turn_token, client_admission = await _register_owned_chat_root(
        resources=resources,
        request=request,
        current_user=current_user,
        conversation_id=conversation.id,
        root_call_id=root_call_id,
        agent_id=agent_db_id,
    )
    # Bind cleanup before the commit await: an uncertain commit still belongs to this exact run.
    state.run_id = f"run_{uuid4().hex[:12]}"
    lifecycle.run_id = state.run_id

    async def _run_committed(run_id: str) -> None:
        await lifecycle.release_conversation_turn_lock()
        if not request.stream:
            state.completion_callback_registered = await _register_completion_callback(request, run_id)
        if on_accepted is not None:
            await on_accepted(run_id)

    if request.retry_failed_turn:
        try:
            admitted_input, _ = await admit_failed_chat_turn_retry(
                request=request,
                current_user=current_user,
                agent=agent,
                agent_db_id=agent_db_id,
                conversation_id=conversation.id,
                message_id=message_id,
                root_call_id=root_call_id,
                origin_type=origin_type,
                accepted_request=accepted_request,
                run_id=state.run_id,
                on_accepted=_run_committed,
            )
        except FailedTurnRetryRefused as exc:
            raise failed_turn_retry_http_error(exc, conversation_id=conversation.id, message_id=message_id) from exc
        state.input_persisted = True
    else:
        started_at = as_utc_aware(eval_environment_now(eval_environment))
        try:
            await accept_chat_turn(
                conversation_id=conversation.id,
                message_id=message_id,
                root_call_id=root_call_id,
                user_id=current_user.user_id,
                agent_id=agent_db_id,
                stream=request.stream,
                origin_type=origin_type,
                client_call_id=request.call_id,
                run_id=state.run_id,
                accepted_request=accepted_request,
                user_started_at=started_at,
            )
        except FailedTurnRetryRefused as exc:
            raise failed_turn_retry_http_error(exc, conversation_id=conversation.id, message_id=message_id) from exc
        await _run_committed(state.run_id)
        async with agent_chat_runtime.conversation_run_freshness(state.run_id):
            admitted_input = await admit_agent_chat_input(
                request=request,
                current_user=current_user,
                agent=agent,
                conversation_id=conversation.id,
                message_id=message_id,
                root_call_id=root_call_id,
                eval_environment=eval_environment,
                accepted_started_at=started_at,
            )
        state.input_persisted = True
    try:
        async with agent_chat_runtime.conversation_run_freshness(state.run_id):
            turn_lease = await await_with_cancellation(
                resources.enter_async_context(
                    hold_root_turn(
                        tenant_id=current_user.tenant_name,
                        conversation_id=conversation.id,
                        run_id=state.run_id,
                        on_wait=on_wait,
                    )
                ),
                cancellation_token=turn_token,
                call_id=root_call_id,
            )
    except RootTurnBusy as exc:
        raise ApiError(
            503,
            ErrorCode.ROOT_TURN_BUSY,
            f"{ERROR_CODE_ROOT_TURN_BUSY}: Another turn on this conversation is still running. Retry shortly.",
            headers={"Retry-After": str(_ROOT_TURN_BUSY_RETRY_AFTER_SECONDS)},
        ) from exc
    resources.enter_context(bind_root_turn(turn_lease))
    if client_admission is not None:
        await begin_client_request_execution(client_admission)
    turn_conversation = (
        conversation
        if is_new_conversation
        else await reload_chat_conversation_for_turn(conversation.id, current_user=current_user, agent_id=agent_db_id)
    )
    return await prepare(turn_conversation, admitted_input), turn_lease, turn_token


async def _resolve_chat_conversation(
    *,
    requested_conversation_id: str | None,
    current_user: AuthenticatedPrincipal,
    owner_user_id: str,
    agent: Any,
    agent_db_id: Any,
    request: BaseAgentRequest,
    conv_metadata: Any,
    origin_type: Any,
    origin_id: Any,
    origin_metadata: Any,
    access_grants: Any,
    context_refs: Any,
    allow_root_agent_switch: bool,
    tool_preflight: Any,
    experiment_id: str | None = None,
) -> tuple[Any, bool]:
    """Resolve (or create) the turn's conversation, honouring the origin path.

    Origin-keyed creation runs tool preflight before the row exists and may stage
    an origin sync; every other request takes the ordinary resolve-or-create.
    Extracted from ``execute_agent_chat`` because that function sits at the
    type checker's complexity ceiling — this branch is the largest self-contained
    piece of it.

    Returns the resolve result and whether an origin sync is pending.
    """
    if requested_conversation_id is None and origin_id is not None:
        resolve_result = await _resolve_origin_conversation_before_sync(
            current_user=current_user,
            owner_user_id=owner_user_id,
            agent_id=agent_db_id,
            title=request.title or "New Conversation",
            metadata=conv_metadata,
            origin_type=origin_type,
            origin_id=origin_id,
            origin_metadata=origin_metadata,
            access_grants=access_grants,
            context_refs=context_refs,
            allow_root_agent_switch=allow_root_agent_switch,
            before_origin_create=_tool_preflight_before_conversation_create(
                state=tool_preflight,
                tool_catalog=agent,
                request=request,
                current_user=current_user,
                surface="chat",
            ),
        )
        return resolve_result, _stage_existing_origin_sync(resolve_result, state=tool_preflight)

    resolve_result = await resolve_or_create_conversation(
        requested_conversation_id=requested_conversation_id,
        current_user=current_user,
        agent_id=agent_db_id,
        title=request.title or "New Conversation",
        metadata=conv_metadata,
        origin_type=origin_type,
        origin_id=origin_id,
        origin_metadata=origin_metadata,
        access_grants=access_grants,
        context_refs=context_refs,
        managed_access_grant_sources=_managed_access_grant_sources_for_request(request),
        allow_root_agent_switch=allow_root_agent_switch,
        experiment_id=experiment_id,
    )
    return resolve_result, False


def _conversation_owner_for_turn(
    request: BaseAgentRequest,
    *,
    current_user: AuthenticatedPrincipal,
    experiment_id: str | None,
    private_evaluation: bool = False,
) -> str:
    """Return who owns a conversation this turn creates.

    Experiment (evaluation) conversations belong to the evaluation service and are shared read-only with the whole
    tenant: every tenant user reviews every evaluation. The principal running the turn (whoever queued it, or an
    eval environment's persona) is the conversation's editor, so it can send the question's later turns into it.
    """
    if experiment_id is None:
        return current_user.user_id
    policy = request.conversation_access or ConversationAccessPolicy()
    request.conversation_access = policy.model_copy(
        update={
            "visibility": "private" if private_evaluation else "tenant",
            "shares": [
                *([] if private_evaluation else policy.shares),
                ConversationAccessShare(user_id=current_user.user_id, access_level="editor"),
            ],
        }
    )
    return EVALUATION_SERVICE_IDENTITY.user_id


def _require_experiment_conversation_origin(
    conversation: ConversationData,
    *,
    experiment_id: str | None,
    skill_preview_draft_id: str | None = None,
) -> None:
    if skill_preview_draft_id is not None and (
        conversation.origin_metadata is None
        or conversation.origin_metadata.get("skill_preview_draft_id") != skill_preview_draft_id
    ):
        raise ApiError(
            409, ErrorCode.SKILL_PREVIEW_CHAT_REQUIRED, "Skill previews require their private draft conversation."
        )
    if experiment_id is None or conversation.origin_type == EXPERIMENT_ORIGIN_TYPE:
        return
    raise ApiError(
        409, ErrorCode.EXPERIMENT_CHAT_REQUIRED, "Internal experiment turns require an experiment-owned conversation."
    )


def _stamp_preflight_step(timings: dict[str, float], name: str, started_at: float) -> None:
    """Record the duration of one preflight operation."""
    timings[name] = round((time.perf_counter() - started_at) * 1000, 1)


def _request_start_stamp(value: float | None) -> float:
    """Return the trusted ingress stamp or start a local end-to-end timer."""
    if value is None:
        return time.perf_counter()
    if type(value) is not float:
        raise ValueError("request_started_at must be a float perf_counter stamp or None")
    return value


def _apply_chat_request_context(
    *,
    request: BaseAgentRequest,
    user_settings: Any,
    agent: Any,
    request_agent_id: str,
) -> Any:
    """Install request-scoped agent settings before concurrent preparation."""
    apply_agent_defaults(request, user_settings, agent)
    set_personalization(_extract_personalization(user_settings))
    set_memory_policy(request.memory_policy, memory_enabled=user_settings["capabilities"]["memoryEnabled"])
    set_agent_id(agent._db_agent_id)
    set_agent_name(agent.name)

    if request.skills is not None:
        set_skills(request.skills)
    if request.artifacts is not None:
        set_artifacts(request.artifacts)
    return _resolve_agent_db_id(agent, request_agent_id)


def _record_agent_run_dispatch_latency(request_context: RuntimeContext, *, request_started_at: float) -> float:
    request_to_agent_run_ms = round((time.perf_counter() - request_started_at) * 1000.0, 1)
    preparation_timings = request_context.preparation_timings_ms
    endpoint_preflight_ms = preparation_timings.get("endpoint_preflight", 0.0)
    preparation_total_ms = preparation_timings.get("total", 0.0)
    prep_to_agent_run_ms = max(0.0, request_to_agent_run_ms - endpoint_preflight_ms - preparation_total_ms)
    request_context.latency_timings_ms = {
        **request_context.latency_timings_ms,
        "request_to_agent_run": request_to_agent_run_ms,
        "prep_to_agent_run": round(prep_to_agent_run_ms, 1),
    }
    return request_to_agent_run_ms


async def execute_non_stream_run(
    *,
    event_generator: Any,
    conversation_id: str,
    message_id: str,
    user_id: str,
    tenant_name: str,
    agent_id: str | None,
    root_call_id: str,
    run_id: str | None,
    schedule_memory: bool,
    lock_lease: RequestLockLease | None,
    persist_error_on_failure: bool,
    build_response: Callable[[list[Any], str, dict[str, Any] | None], Awaitable[dict[str, Any]]],
    include_trace_phases: bool = False,
    execution_resources: contextlib.AsyncExitStack | None = None,
) -> dict[str, Any]:
    """Consume a non-stream agent run and finalize its durable state.

    Runs in a dedicated task that the request handler awaits behind
    ``asyncio.shield``, so a client disconnect (e.g. the caller's HTTP
    timeout) cancels only the request handler — the run completes and
    persists server-side, and a retry with the same ``message_id`` replays
    the terminal payload via the dedup path. Explicit cancellation is
    unaffected: the cancel endpoints flip the run's cooperative cancellation
    token, which surfaces as a root cancelled terminal outcome and derives a
    ``cancelled`` run status here. Because the request handler may be gone
    before the run finishes, this task owns all execution-phase
    cleanup (run finalization, dedup lock release, error persistence); the
    handler's exception clauses skip those steps once execution is handed
    off to this task.

    ``build_response`` shapes the surface-specific success payload from the
    collected events / derived run status; ``persist_error_on_failure``
    controls whether a failed run writes an error assistant message (chat and
    direct sub-agent do; direct tool surfaces failure via its execution part).
    """
    run_finalized = False

    async def _project_run_markers() -> AsyncIterator[Any]:
        async with contextlib.aclosing(event_generator) as guarded:
            async for event in guarded:
                await agent_chat_runtime.record_conversation_run_event_markers(
                    event=event,
                    conversation_id=conversation_id,
                    user_id=user_id,
                    run_id=run_id,
                )
                yield event

    try:
        # Heartbeat the run row while the agent executes: a shielded run can
        # outlive the staleness threshold, and without the heartbeat
        # stale-run recovery would fail it mid-flight.
        async with agent_chat_runtime.conversation_run_freshness(run_id):
            events = await collect_events_to_json(
                _project_run_markers(),
                include_trace_phases=include_trace_phases,
            )
        final_status, error_info = await _finish_conversation_run_from_events(
            events=events,
            conversation_id=conversation_id,
            user_id=user_id,
            agent_id=agent_id,
            run_id=run_id,
            root_call_id=root_call_id,
            persist_error_on_failure=persist_error_on_failure,
        )
        run_finalized = True
        # Mirror the detached streaming path: only schedule sleep-time
        # memory processing on a successful run. Failed/errored runs
        # leave the memory tier untouched so a partial or broken turn
        # doesn't seed misleading recollections.
        if final_status == "completed" and schedule_memory:
            schedule_memory_creation(
                conversation_id,
                user_id,
                tenant_name,
                agent_id=agent_id,
            )
        return await build_response(events, final_status, error_info)
    except (asyncio.CancelledError, Exception) as exc:
        if run_finalized:
            # The run already finalized to its durable terminal status (the
            # run row reflects the true outcome) before this failure — it can
            # only have come from response shaping (``build_response``'s DB
            # read). Surfacing it as a failed turn here would corrupt a
            # conversation that actually succeeded: it would overwrite the
            # finalized status and persist a spurious is_error part onto a
            # completed turn. Re-raise so the caller still sees the error,
            # but leave the finalized run/conversation state untouched.
            raise
        if isinstance(exc, asyncio.CancelledError):
            await agent_chat_runtime.settle_conversation_run(
                run_id=run_id,
                status="cancelled",
                error_info=None,
            )
            raise

        error_info = _error_info(exc, root_call_id)
        try:
            if persist_error_on_failure:
                await _persist_error_assistant_message(
                    conversation_id,
                    error_type=error_info["error_type"],
                    error_message=error_info["error_message"],
                    error_info=error_info,
                    root_call_id=root_call_id,
                )
        finally:
            await agent_chat_runtime.settle_conversation_run(
                run_id=run_id,
                status="failed",
                error_info=error_info,
            )
        raise
    finally:
        try:
            # The run is settled; release the turn's cancellation handle and root-turn lease.
            if execution_resources is not None:
                await execution_resources.aclose()
        finally:
            # LLM work is done; release the dedup lock eagerly so fast-follow
            # retries replay the persisted turn instead of waiting out the TTL.
            if lock_lease is not None:
                try:
                    await lock_lease.release()
                except Exception:  # noqa: BLE001 — cleanup must not mask the run outcome
                    runtime_events.log_chat_lock_release_failed(logger, conversation_id, exc_info=True)


async def execute_prepared_run(
    *,
    lifecycle: _ExecutionLifecycle,
    conversation_id: str,
    message_id: str,
    user_id: str,
    tenant_name: str,
    agent_id: str | None,
    stream: bool,
    surface: str,
    event_generator: Any,
    schedule_memory: bool,
    persist_error_on_failure: bool,
    build_non_stream_response: Callable[[list[Any], str, dict[str, Any] | None], Awaitable[dict[str, Any]]],
    detached_description: str,
    build_in_progress_response: Callable[[], Awaitable[dict[str, Any]]] | None = None,
    build_accepted_response: Callable[[], Awaitable[Any]] | None = None,
    include_trace_phases: bool = False,
    cancel_on_request_cancel: Callable[[], Awaitable[None]] | None = None,
    delivery: AgentDelivery | None = None,
) -> Any:
    """Run an already-prepared agent generator and hand off its selected delivery.

    Shared tail for the chat / direct-tool / direct-sub-agent endpoints once
    each has done its own prep (auth, conversation resolve, agent input,
    ``lifecycle.run_id`` from ``start_conversation_run``). The lifecycle's
    exactly-once lock/slot release is preserved across every exit:
    * **Stream** — move the SSE lease into the response and hand the generator
      to the detached consumer. Request-lock ownership remains independent;
      ``hand_off()`` only governs that lock and run finalization.
    * **Non-stream success** — the shielded run task owns the lease release
      (eagerly, in its ``finally``) and ``hand_off()`` is flipped before the
      shield await so a client disconnect does not strand the lease.
    * **Non-stream with a registered completion callback** — return the
      accepted (202) acknowledgement immediately after hand-off while the
      adopted execution task continues. Takes precedence over the automated
      in-progress payload below: a caller that registered a callback has said
      it is not reading this response for the answer.
    * **Automated non-stream chat** — return its persisted in-progress payload
      immediately after hand-off while the adopted execution task continues.
    * **Non-stream client disconnect** — the shielded task keeps running and
      is adopted so it completes, persists, and releases the lease; the
      handler re-raises ``CancelledError`` with the lease already handed off.
    * **Setup failure before hand-off** — control returns to the caller's
      except ladder with the lease still held, where ``fail`` /
      ``release_lock_if_unhanded`` release it exactly once.
    """
    if stream:
        response = await start_detached_agent_events(
            delivery=delivery,
            tenant_name=tenant_name,
            conversation_id=conversation_id,
            root_call_id=lifecycle.runtime_call_id,
            event_generator=event_generator,
            include_trace_phases=include_trace_phases,
            run_detached=lambda relay: consume_detached_chat_stream(
                event_generator=event_generator,
                relay=relay,
                conversation_id=conversation_id,
                user_id=user_id,
                tenant_name=tenant_name,
                agent_id=agent_id,
                root_call_id=lifecycle.runtime_call_id,
                lock_lease=lifecycle.lock_lease,
                conversation_run_id=lifecycle.run_id,
                schedule_memory=schedule_memory,
                execution_resources=lifecycle.execution_resources,
            ),
            description=detached_description,
            sse_lease=lifecycle.take_sse_lease(),
        )
        lifecycle.hand_off()
        return response

    # Consume the agent run in a dedicated task shielded from request
    # cancellation: a client disconnect (e.g. the caller's HTTP timeout) must
    # not cancel the run mid-flight. Explicit cancels are unaffected.
    execution_task = asyncio.create_task(
        execute_non_stream_run(
            event_generator=event_generator,
            conversation_id=conversation_id,
            message_id=message_id,
            user_id=user_id,
            tenant_name=tenant_name,
            agent_id=agent_id,
            root_call_id=lifecycle.runtime_call_id,
            run_id=lifecycle.run_id,
            schedule_memory=schedule_memory,
            execution_resources=lifecycle.execution_resources,
            lock_lease=lifecycle.lock_lease,
            persist_error_on_failure=persist_error_on_failure,
            build_response=build_non_stream_response,
            include_trace_phases=include_trace_phases,
        ),
        name=f"non_stream_{surface}_{lifecycle.runtime_call_id}",
    )
    lifecycle.hand_off()

    execution_adopted = False

    def _adopt_execution(description: str) -> None:
        nonlocal execution_adopted
        if execution_adopted:
            return
        execution_adopted = True

        async def _await_execution() -> None:
            await execution_task

        fire_and_forget(_await_execution(), description=description)

    try:
        if build_accepted_response is not None:
            _adopt_execution(f"accepted non-stream {surface} execution {conversation_id}")
            receipt = await build_accepted_response()
            return delivery(receipt) if delivery is not None else receipt
        if build_in_progress_response is not None:
            _adopt_execution(f"in-progress non-stream {surface} execution {conversation_id}")
            return await build_in_progress_response()
        return await asyncio.shield(execution_task)
    except asyncio.CancelledError:
        try:
            if cancel_on_request_cancel is not None:
                await cancel_on_request_cancel()
        finally:
            # Client disconnected mid-run. Adopt the still-running task so it
            # completes, persists the run, and drains on shutdown, even when
            # cancellation delivery itself fails.
            _adopt_execution(f"client-disconnected non-stream {surface} execution {conversation_id}")
        raise
