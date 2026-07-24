# pyright: reportArgumentType=false
"""
Agent Execution Endpoints.

This module contains endpoints for executing agents, tools, and sub-agents
"""

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
import contextlib
from dataclasses import dataclass
from datetime import datetime, timezone
import time
from typing import Any, NamedTuple, Protocol

from fastapi import APIRouter, Depends, HTTPException, Path, Security
from fastapi.security import HTTPAuthorizationCredentials

from app.endpoints.chat_configuration_events import (
    persist_applied_chat_configuration_changes_best_effort,
    validate_applied_chat_configuration_changes,
)
from app.endpoints.chat_preparation import (
    _GATHER_TIMEOUT_CONTEXT_BLOCKS,
    _build_prompt_block_sources_for_agent,
    _cancel_and_drain_tasks,
    _load_child_sub_agents,
    _prepare_active_goal_checkpoint_target,
    _prepare_agent_chat_run,
    _PreparedActiveGoal,
    _with_required_timeout,
    refresh_active_goal_runtime_prompt_block,
)
from app.endpoints.conversations import _generate_title_background
from app.endpoints.detached_stream import (
    _consume_detached_chat_stream,
    _DetachedSseRelay,
    _fail_preflight_detached_stream,
    _recover_duplicate_detached_stream,
    _start_detached_sse_response,
)
from app.endpoints.knowledge_base_scope import resolve_requested_agent_knowledge_base_scope
from app.endpoints.principal_guards import (
    MACHINE_AGENT_CHAT_SCOPE,
    MACHINE_EVAL_CHAT_SCOPE,
    require_scoped_machine_principal,
    require_user_or_scoped_machine_principal_any,
)
from app.endpoints.request_context import (
    resolve_request_tool_context_admin as _resolve_request_tool_context_admin,
    set_request_tool_context as _set_request_tool_context,
    set_resolved_request_tool_context as _set_resolved_request_tool_context,
)
from app.endpoints.shared import (
    CALL_ID_MAX_LENGTH,
    CALL_ID_PATTERN,
    CONVERSATION_ACCESS_MANAGED_GRANT_SOURCES,
    CONVERSATION_ACCESS_SHARE_GRANT_SOURCE,
    CONVERSATION_ACCESS_VISIBILITY_GRANT_SOURCE,
    ERROR_CODE_ALREADY_PROCESSED,
    ERROR_CODE_DUPLICATE_IN_FLIGHT,
    ERROR_CODE_TURN_IN_FLIGHT,
    BaseAgentRequest,
    _agent_text_response_payload,
    _existing_chat_response_payload,
    _existing_chat_stream_event,
    _persist_error_assistant_message,
    _presented_artifacts_payload,
    _resolve_agent_db_id,
    _workflow_updated_context_from_events,
    conflict_error,
    conversation_access_policy_to_grants,
    get_agent_by_id,
    logger,
    require_conversation_agent_scope,
    require_main_agent,
    resolve_memory_policy,
)
from app.endpoints.sse_event_shapes import stream_accepted_event, stream_progress_event, stream_run_started_event
from app.middleware.auth0_middleware import (
    AuthenticatedPrincipal,
    get_current_principal,
    get_current_user,
    security,
)

# Third-party / framework imports
from framework.agents.agent_factory import AgentFactory
from framework.agents.conversation_memory import (
    HistoryBudgetExceeded,
)
from framework.cancellation import is_call_active
from framework.context.tool_context import (
    get_tenant_id,
    set_agent_id,
    set_agent_name,
    set_artifacts,
    set_is_tenant_admin,
    set_knowledge_bases,
    set_memory_policy,
    set_personalization,
    set_skills,
    set_tool_approval_policies,
    set_tools,
)
from framework.database.base import (
    AGENT_LAB_ORIGIN_TYPE,
    CONVERSATION_RUN_IN_FLIGHT_AGENT_STATUSES,
    ConversationData,
    conversation_access_satisfies,
)
from framework.database.connection import get_database
from framework.evals.context import fixture_eval_tool_catalog_scope
from framework.exceptions import FrameworkError
from framework.execution.request_preparation import (
    _extract_personalization,
    _load_prompt_configs,
    _load_user_settings,
)
from framework.execution.runtime_context import RuntimeContext
from framework.execution.scoped_runtime import (
    apply_runtime_effective_resources_to_request,
    merge_runtime_effective_settings,
    runtime_model_policy_overlay,
)
from framework.guardrails.prompt_guardrails import prepare_prompt_guardrails
from framework.llm.utils import extract_provider
from framework.memory.sleep_time import schedule_memory_creation
from framework.observability.request_debug import request_debug_capture
from framework.observability.tracing import tag_span
from framework.prompts.block_registry import prompt_block_registry
from framework.prompts.db_blocks import (
    load_db_prompt_blocks,
    registered_prompt_block_overrides,
)
from framework.security.redaction import redact_text, redact_value
from framework.services import agent_chat_runtime
from framework.services.access_control_service import require_conversation_access
from framework.services.agent_chat_error_classifier import (
    enrich_error_info,
)
from framework.services.agent_lab_conversations import is_agent_lab_child_conversation
from framework.services.conversation_service import (
    ConversationService,
)
from framework.services.goal_checkpoint_controller import checkpoint_active_goal_after_run_best_effort
from framework.services.tenant_llm_service import resolve_tenant_model
from framework.streaming.artifact_parsers import prime_tenant_artifact_types_best_effort
from framework.utils.async_tasks import fire_and_forget
from framework.utils.conversation_serializer import serialize_conversation_follow_up
from framework.utils.event_collection import collect_events_to_json

# Import execution utilities directly
from framework.utils.kwargs_utils import (
    build_call_id,
    build_capability_overrides,
    build_execution_kwargs,
    extract_client_continuation_ids,
)
from framework.utils.request_dedup import (
    RequestLockLease,
    get_request_lock_owner_token,
    try_acquire_request_lock,
)
from framework.utils.sse import (
    DEFAULT_SSE_CONNECTION_TIMEOUT,
    SseSlotLease,
    acquire_sse_slot_or_503,
    create_sse_response,
    release_sse_slot,
    try_acquire_sse_slot,
)

# Create router with authentication required for all routes
router = APIRouter(
    prefix="/agent",
    tags=["agent-execution"],
)

_FOLLOW_UP_MUTEX_WAIT_STATUS_AFTER_SECONDS = 1.0
_FOLLOW_UP_MUTEX_WAIT_STATUS_PHASE = "conversation_follow_up_wait"
_FOLLOW_UP_MUTEX_WAIT_STATUS = "Waiting for a background update on this conversation to finish..."
internal_router = APIRouter(
    prefix="/internal/evals",
    tags=["agent-execution"],
)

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


_CONVERSATION_TURN_LOCK_MESSAGE = "__agentflow_conversation_turn__"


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


async def _init_authenticated_request(
    *,
    current_user: AuthenticatedPrincipal,
    credentials: HTTPAuthorizationCredentials | None,
    agent_id: str,
) -> tuple[dict[str, Any], Any]:
    """Common request init: bind auth context, then load request dependencies.

    Returns (user_settings, agent).
    """
    _set_resolved_request_tool_context(
        current_user=current_user,
        credentials=credentials,
        is_tenant_admin=False,
    )
    user_settings, agent, is_tenant_admin = await asyncio.gather(
        _load_user_settings(current_user.user_id),
        get_agent_by_id(agent_id),
        _resolve_request_tool_context_admin(current_user),
    )
    set_is_tenant_admin(is_tenant_admin)
    return user_settings, agent


def _apply_user_setting_defaults(
    request: Any,
    user_settings: dict[str, Any],
    *,
    include_model: bool,
    include_reasoning_defaults: bool = True,
) -> None:
    """Apply persisted per-user chat defaults unless the request overrides them."""
    if include_model and not request.model:
        request.model = user_settings["model"]["selectedModel"]

    if include_reasoning_defaults:
        general_settings = user_settings["general"]
        if request.reasoning_effort is None:
            request.reasoning_effort = general_settings["reasoningEffort"]
        if request.reasoning_summary is None:
            request.reasoning_summary = general_settings["reasoningSummary"]

    request.memory_policy = resolve_memory_policy(request.memory_policy, user_settings)


def _apply_direct_sub_agent_setting_defaults(
    request: Any,
    user_settings: dict[str, Any],
) -> None:
    """Apply defaults for direct sub-agent chat without inheriting main-chat reasoning."""
    _apply_user_setting_defaults(request, user_settings, include_model=False, include_reasoning_defaults=False)

    if request.reasoning_effort is None:
        sub_agent_reasoning_effort = user_settings["model"]["subAgentReasoningEffort"]
        if sub_agent_reasoning_effort is not None:
            request.reasoning_effort = sub_agent_reasoning_effort


def _build_runtime_kwargs(
    request: Any,
    *,
    user_id: str,
    include_capability_overrides: bool = False,
    include_llm_overrides: bool = False,
) -> dict[str, Any]:
    """Build execution kwargs for one authenticated request."""
    kwargs = build_execution_kwargs(
        request,
        include_capabilities=False,
        include_llm_overrides=include_llm_overrides,
    )
    kwargs["user_id"] = user_id

    if include_capability_overrides:
        kwargs.update(build_capability_overrides(request))

    if include_llm_overrides:
        if request.reasoning_effort is not None:
            kwargs["reasoning_effort"] = request.reasoning_effort
        if request.reasoning_summary is not None:
            kwargs["reasoning_summary"] = request.reasoning_summary
        if request.tool_choice is not None:
            kwargs["tool_choice"] = request.tool_choice
    for field in ("voice", "style", "verbosity"):
        value = getattr(request, field, None)
        if value is not None:
            kwargs[field] = value

    return kwargs


async def _ensure_runtime_call_id_available(call_id: str) -> None:
    if await is_call_active(call_id):
        raise HTTPException(status_code=409, detail=f"Active call_id already exists: {call_id}")


def _runtime_call_id(request: Any, prefix: str) -> str:
    """Generate a server-side runtime call id for cancellation tracking.

    Client-supplied ``request.call_id`` values are validated for shape but
    never used as the runtime cancellation handle — they are treated as
    informational ``client_call_id`` only. This keeps the cancellation
    namespace under server control so a malicious client cannot collide
    with another in-flight execution's handle.
    """
    requested_call_id = getattr(request, "call_id", None)
    if requested_call_id is not None:
        if not isinstance(requested_call_id, str):
            raise HTTPException(status_code=422, detail="call_id must be a string")
        if not requested_call_id:
            raise HTTPException(status_code=422, detail="call_id must be a non-empty string")
        if len(requested_call_id) > CALL_ID_MAX_LENGTH:
            raise HTTPException(status_code=422, detail=f"call_id must be {CALL_ID_MAX_LENGTH} characters or fewer")
        if not CALL_ID_PATTERN.fullmatch(requested_call_id):
            raise HTTPException(
                status_code=422,
                detail="call_id may only contain letters, numbers, underscores, hyphens, periods, and colons",
            )
    return build_call_id(prefix)


def _conversation_origin_from_request(
    request: Any,
    *,
    default_origin_type: str,
    default_surface: str | None = None,
) -> tuple[str, str | None, dict[str, Any] | None]:
    """Build conversation origin fields from already-validated request data."""
    request_origin_type = getattr(request, "origin_type", None)
    origin_type = default_origin_type if request_origin_type is None else request_origin_type
    origin_id = getattr(request, "origin_id", None)
    origin_metadata = dict(getattr(request, "origin_metadata", None) or {})
    if default_surface and "surface" not in origin_metadata:
        origin_metadata["surface"] = default_surface
    return origin_type, origin_id, origin_metadata or None


def _conversation_context_refs_from_request(request: Any) -> list[dict[str, Any]] | None:
    context_refs = getattr(request, "context_refs", None)
    if context_refs is None:
        return None
    return [dict(ref) for ref in context_refs]


def _conversation_creation_payload_from_request(
    request: Any,
    *,
    default_origin_type: str,
    default_surface: str | None = None,
    extra_metadata: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], str, str | None, dict[str, Any] | None, list[dict[str, Any]], list[dict[str, Any]] | None]:
    origin_type, origin_id, origin_metadata = _conversation_origin_from_request(
        request,
        default_origin_type=default_origin_type,
        default_surface=default_surface,
    )
    metadata: dict[str, Any] = {
        "auto_created": True,
        "first_message_at": datetime.now(timezone.utc).isoformat(),
    }
    if extra_metadata:
        metadata.update(extra_metadata)
    access_grants = conversation_access_policy_to_grants(
        getattr(request, "conversation_access", None),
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


def _managed_access_grant_sources_for_request(request: Any) -> frozenset[str] | None:
    if getattr(request, "conversation_access", None) is None:
        return None
    return CONVERSATION_ACCESS_MANAGED_GRANT_SOURCES


class _ToolCatalogResolver(Protocol):
    def resolve_selected_tool_names(
        self,
        selected_tools: list[str] | None,
        *,
        request_context: RuntimeContext | None = None,
    ) -> set[str]: ...


def _resolve_selected_tools_for_request(
    tool_catalog: _ToolCatalogResolver,
    request: BaseAgentRequest,
    *,
    request_context: RuntimeContext | None = None,
) -> set[str]:
    """Resolve ``request.selected_tools`` to enabled tool names, raising 400 on unknowns.

    ``None`` resolves to the full assigned catalog, an empty list resolves to
    no tools, and a non-empty list resolves to the requested assigned subset.
    Selecting ``planning`` also resolves its assigned ``update_plan`` lifecycle
    companion. ``tool_choice`` and ``tool_approval_policies`` validate against
    that same resolved set.
    """
    try:
        return tool_catalog.resolve_selected_tool_names(request.selected_tools, request_context=request_context)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


def _request_needs_tool_validation(request: BaseAgentRequest) -> bool:
    """Whether any tool-selection field requires catalog-aware validation.

    Every request still resolves and binds its exact callable tool names before
    prompt blocks render; this only skips the additional choice/policy checks.
    """
    return bool(
        request.selected_tools is not None
        or (request.tool_choice is not None and request.tool_choice != "auto")
        or request.tool_approval_policies is not None
    )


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


def _resolve_and_validate_tools(
    tool_catalog: _ToolCatalogResolver,
    request: BaseAgentRequest,
    current_user: AuthenticatedPrincipal,
    *,
    request_context: RuntimeContext | None = None,
) -> str | dict[str, list[str]] | None:
    """Resolve and bind the turn's tool catalog, then run every tool-gate check.

    Validates ``selected_tools``, ``tool_choice``, and binds
    ``tool_approval_policies`` against a single catalog resolution, returning
    the resolved approval-policy context (or ``None``). The exact callable set
    is always bound before prompt blocks render.
    Prompt snapshots are built before ``Agent._prepare_run``, so the resolved
    catalog is bound even when the request does not configure a tool filter.
    Validation and approval-policy work still short-circuit when none of those
    fields are present.
    """
    selected_tool_names = _resolve_selected_tools_for_request(
        tool_catalog,
        request,
        request_context=request_context,
    )
    set_tools(selected_tool_names)
    if not _request_needs_tool_validation(request):
        return None
    _validate_tool_choice_for_request(
        tool_catalog,
        request,
        selected_tool_names,
        request_context=request_context,
    )
    return _bind_tool_approval_policies(
        tool_catalog,
        request,
        current_user,
        selected_tool_names,
        request_context=request_context,
    )


def _tool_choice_function_name(tool_choice: str | dict[str, Any] | None) -> str | None:
    if not isinstance(tool_choice, dict):
        return None
    function = tool_choice.get("function")
    if not isinstance(function, dict):
        return None
    name = function.get("name")
    return name if isinstance(name, str) else None


def _validate_tool_choice_for_request(
    tool_catalog: _ToolCatalogResolver,
    request: BaseAgentRequest,
    available_tool_names: set[str],
    *,
    request_context: RuntimeContext | None = None,
) -> None:
    if request.tool_choice is None or request.tool_choice == "auto":
        return
    if not available_tool_names:
        raise HTTPException(status_code=422, detail="tool_choice requires at least one enabled tool")
    if request.tool_choice == "required":
        return

    function_name = _tool_choice_function_name(request.tool_choice)
    if function_name is None:
        raise HTTPException(status_code=422, detail="tool_choice function choice is malformed")
    try:
        resolved_tool_names = tool_catalog.resolve_selected_tool_names(
            [function_name],
            request_context=request_context,
        )
    except ValueError:
        resolved_tool_names = set()
    if not resolved_tool_names:
        raise HTTPException(status_code=422, detail=f"tool_choice references unknown tool: {function_name}")
    if not resolved_tool_names <= available_tool_names:
        raise HTTPException(
            status_code=422,
            detail=f"tool_choice references a tool excluded by selected_tools: {function_name}",
        )


def _resolve_policy_tool_names(
    tool_catalog: _ToolCatalogResolver,
    tool_names: list[str],
    *,
    field_name: str,
    request_context: RuntimeContext | None = None,
) -> set[str]:
    resolved: set[str] = set()
    unresolved: list[str] = []
    for tool_name in tool_names:
        try:
            names = tool_catalog.resolve_selected_tool_names([tool_name], request_context=request_context)
        except ValueError:
            names = set()
        if not names:
            unresolved.append(tool_name)
        resolved.update(names)
    if unresolved:
        raise HTTPException(status_code=400, detail=f"{field_name} contains unknown tools: {sorted(unresolved)}")
    return resolved


def _bind_tool_approval_policies(
    tool_catalog: _ToolCatalogResolver,
    request: BaseAgentRequest,
    current_user: AuthenticatedPrincipal,
    selected_tool_names: set[str],
    *,
    request_context: RuntimeContext | None = None,
) -> str | dict[str, list[str]] | None:
    policy = request.tool_approval_policies
    if policy is None:
        return None
    if current_user.principal_type != "machine":
        raise HTTPException(
            status_code=403,
            detail="tool_approval_policies can only be set by trusted workflow execution.",
        )
    if isinstance(policy, str):
        set_tool_approval_policies(policy)
        return policy

    always_require_approval = _resolve_policy_tool_names(
        tool_catalog,
        policy.always.tool_names if policy.always else [],
        field_name="tool_approval_policies.always.tool_names",
        request_context=request_context,
    )
    never_require_approval = _resolve_policy_tool_names(
        tool_catalog,
        policy.never.tool_names if policy.never else [],
        field_name="tool_approval_policies.never.tool_names",
        request_context=request_context,
    )
    conflict = always_require_approval & never_require_approval
    if conflict:
        raise HTTPException(
            status_code=400,
            detail=f"tool_approval_policies contains conflicting tools: {sorted(conflict)}",
        )
    unavailable_tools = (always_require_approval | never_require_approval) - selected_tool_names
    if unavailable_tools:
        raise HTTPException(
            status_code=400,
            detail=f"tool_approval_policies can only reference enabled tools: {sorted(unavailable_tools)}",
        )

    resolved_policy: dict[str, list[str]] = {}
    if always_require_approval:
        resolved_policy["always"] = sorted(always_require_approval)
    if never_require_approval:
        resolved_policy["never"] = sorted(never_require_approval)
    set_tool_approval_policies(resolved_policy)
    return resolved_policy


def _conversation_needs_auto_title(conversation: Any) -> bool:
    title = getattr(conversation, "title", None)
    if title is None:
        return True
    if not isinstance(title, str):
        return False
    normalized = title.strip()
    return not normalized or normalized == _DEFAULT_CONVERSATION_TITLE


class ConversationResolveResult(NamedTuple):
    was_created: bool
    conversation: ConversationData


def _conversation_allows_root_agent_switch(
    conversation: ConversationData,
    *,
    allow_root_agent_switch: bool,
) -> bool:
    """Allow switching for the public chat surface and legacy user-chat rows.

    Older user-chat conversations predate ``origin_type`` and therefore have
    ``None`` here. Explicit non-user origins remain pinned to their stored
    agent through the normal scope check.
    """
    origin_type = getattr(conversation, "origin_type", None)
    return allow_root_agent_switch and origin_type in (None, "user_chat")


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
        raise HTTPException(status_code=400, detail="Agent Lab conversations must be created through Agent Lab")
    existing = await ConversationService.find_conversation_by_origin(
        owner_user_id=current_user.user_id,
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
            conversation,
            current_user=current_user,
            agent_id=agent_id,
            allow_root_agent_switch=allow_root_agent_switch,
        )
    return ConversationResolveResult(was_created=was_created, conversation=conversation)


async def _resolve_or_create_conversation(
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
) -> ConversationResolveResult:
    """Resolve a conversation handle for a request, creating it when absent.

    Continuations require editor access because this path appends a new turn.
    """
    if requested_conversation_id is not None:
        existing = await ConversationService.get_conversation(
            requested_conversation_id,
            user_id=current_user.user_id,
        )
        if existing is None or not conversation_access_satisfies(existing.access_level, "editor"):
            raise HTTPException(
                status_code=404,
                detail=f"Conversation {requested_conversation_id} not found.",
            )
        if not _conversation_allows_root_agent_switch(
            existing,
            allow_root_agent_switch=allow_root_agent_switch,
        ):
            require_conversation_agent_scope(existing, agent_id)
        requested_agent_lab_origin = origin_type == AGENT_LAB_ORIGIN_TYPE
        existing_agent_lab_origin = getattr(existing, "origin_type", None) == AGENT_LAB_ORIGIN_TYPE
        if (requested_agent_lab_origin or existing_agent_lab_origin) and not is_agent_lab_child_conversation(existing):
            raise HTTPException(
                status_code=400,
                detail=f"Conversation {requested_conversation_id} is not an Agent Lab lane conversation.",
            )
        return ConversationResolveResult(was_created=False, conversation=existing)

    if origin_type == AGENT_LAB_ORIGIN_TYPE:
        raise HTTPException(status_code=400, detail="Agent Lab conversations must be created through Agent Lab")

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
        raise HTTPException(
            status_code=400,
            detail={
                "error_code": "agent_not_chat_root",
                "message": f"Agent {agent_name} cannot be selected as a chat root.",
            },
        )
    if getattr(conversation, "agent_id", None) == agent_id:
        return conversation

    updated = await ConversationService.update_conversation(
        conversation.id,
        agent_id=agent_id,
    )
    if updated is None:
        raise HTTPException(status_code=404, detail=f"Conversation {conversation.id} not found.")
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
) -> dict[str, Any]:
    assistant_payload = await _agent_text_response_payload(conversation_id, root_call_id)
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
        **assistant_payload,
        **artifacts_payload,
    }
    updated_context = _workflow_updated_context_from_events(
        events=events,
        origin_metadata=origin_metadata,
        assistant_payload=assistant_payload,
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


async def _guard_conversation_turn_serialization(
    *,
    lifecycle: "_ExecutionLifecycle",
    current_user: AuthenticatedPrincipal,
    conversation_id: str,
    lock_ttl_sec: int,
) -> None:
    """Reject a second concurrent turn on a conversation that already has one.

    The per-turn request lock keys on ``(conversation, message_id)``, so two
    sends with DIFFERENT message_ids to the same conversation would both pass
    it, both rebuild history without the other's turn, reserve interleaving
    seq blocks, and stream two assistant answers into one thread.

    Race reasoning. Two simultaneous submits could both query
    ``_active_conversation_run`` before either has created its run row and both
    see ``None``. To close that window we hold a conversation-scoped Redis lock
    (keyed on the conversation, independent of message_id) across the
    check-then-create span: only one submit acquires it, the other gets 409
    ``duplicate_in_flight`` here. The winner keeps the lock until its run row
    exists (released in the stream/non-stream paths right after run creation),
    after which the in-flight-run query — not the lock — gates further submits.
    The TTL is a backstop only; the explicit release covers the normal path so
    a fast-follow legitimate turn never waits it out.

    This guard is skipped for regenerate, which intentionally supersedes any
    in-flight run (it cancels them before cascading), and for non-origin fresh
    conversations. Origin-keyed creators serialize because a unique-key race
    can resolve multiple nominally new requests onto the same conversation.
    """
    acquired = await try_acquire_request_lock(
        tenant_id=current_user.tenant_name,
        conversation_id=conversation_id,
        message_id=_CONVERSATION_TURN_LOCK_MESSAGE,
        ttl_sec=lock_ttl_sec,
    )
    if not acquired:
        raise conflict_error(
            error_code=ERROR_CODE_DUPLICATE_IN_FLIGHT,
            message=(
                "Another turn is being submitted on this conversation. Retry once it is accepted, "
                "or attach to the conversation stream."
            ),
            extra={"conversation_id": conversation_id},
        )
    lifecycle.conversation_turn_lock_lease = RequestLockLease(
        tenant_id=current_user.tenant_name,
        conversation_id=conversation_id,
        message_id=_CONVERSATION_TURN_LOCK_MESSAGE,
        owner_token=get_request_lock_owner_token(
            tenant_id=current_user.tenant_name,
            conversation_id=conversation_id,
            message_id=_CONVERSATION_TURN_LOCK_MESSAGE,
        ),
    )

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
    return (
        exc.status_code == 409
        and isinstance(exc.detail, dict)
        and exc.detail.get("error_code") == ERROR_CODE_ALREADY_PROCESSED
    )


async def _existing_chat_turn_response(
    *,
    existing_response: dict[str, Any],
    stream: bool,
    lock_lease: RequestLockLease | None,
) -> Any:
    # The turn already ran; free the dedup slot now so a fast-follow retry
    # replays the persisted turn instead of waiting out the TTL.
    if lock_lease is not None:
        await lock_lease.release()
    if stream:
        return create_sse_response(
            _existing_chat_stream_events(existing_response),
            cancel_on_disconnect=False,
        )
    return existing_response


def _http_exception_message(http_exc: HTTPException) -> str:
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
    derivation that each variant needs lives in one place: ``HTTPException``
    pins its own status code, ``HistoryBudgetExceeded`` surfaces as a 413
    with a recoverable-context message, and any other exception falls back
    to its redacted type/message.
    """
    if isinstance(exc, HTTPException):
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
        try:
            error_info = redact_value(exc.to_error_info().model_dump())
        except (ValueError, TypeError, RuntimeError):
            error_info = None
        if isinstance(error_info, dict):
            return enrich_error_info(error_info, exc=exc, request_id=request_id)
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

    def hand_off(self) -> None:
        self.handed_off = True
        if self.sse_lease is not None:
            self.sse_lease.handed_off = True

    def release_sse_slot(self) -> None:
        if self.sse_lease is not None:
            self.sse_lease.release_if_unhanded()
            if self.sse_lease.released:
                self.sse_lease = None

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
        except Exception as exc:  # noqa: BLE001 — cleanup must never mask the turn outcome
            logger.warning(f"Failed to release conversation-turn lock for {lease.conversation_id}: {exc}")

    async def release_lock_if_unhanded(self) -> None:
        await self.release_conversation_turn_lock()
        # After handoff the detached consumer / shielded task owns the lease
        # and releases it once execution finishes — releasing here would free
        # the dedup slot out from under the still-running turn.
        if self.lock_lease is not None and not self.handed_off:
            await self.lock_lease.release()

    async def fail(self, *, status: str, error_info: dict[str, Any] | None = None) -> None:
        self.release_sse_slot()
        if not self.handed_off and self.run_id and not self.run_finalized:
            await agent_chat_runtime.finish_conversation_run_best_effort(
                run_id=self.run_id,
                status=status,
                error_info=error_info,
            )
            self.run_finalized = True


@dataclass(slots=True)
class _ToolPreflightState:
    approval_policy_context: str | dict[str, list[str]] | None = None
    prepared_active_goal: _PreparedActiveGoal | None = None


async def _prepare_tool_preflight(
    conversation: ConversationData | None,
    *,
    state: _ToolPreflightState,
    tool_catalog: _ToolCatalogResolver,
    request: BaseAgentRequest,
    current_user: AuthenticatedPrincipal,
    surface: str,
) -> None:
    """Resolve tool controls against the runtime visibility for this turn."""
    if conversation is None:
        state.prepared_active_goal = _PreparedActiveGoal(snapshot=None, duration_ms=None)
    else:
        state.prepared_active_goal = await _prepare_active_goal_checkpoint_target(
            conversation,
            conversation_id=conversation.id,
            surface=surface,
        )
    state.approval_policy_context = _resolve_and_validate_tools(
        tool_catalog,
        request,
        current_user,
        request_context=RuntimeContext(goal_mode_active=state.prepared_active_goal.snapshot is not None),
    )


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


async def _complete_tool_preflight_and_origin_sync(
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


@dataclass(slots=True)
class _GoalCheckpointTarget:
    goal_id: str | None = None
    goal_version: int | None = None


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
    if lock_conversation_id is not None and lock_message_id is not None:
        acquired = await try_acquire_request_lock(
            tenant_id=current_user.tenant_name,
            conversation_id=lock_conversation_id,
            message_id=lock_message_id,
            ttl_sec=lock_ttl_sec,
        )
        if not acquired:
            if duplicate_error_code is not None:
                raise conflict_error(error_code=duplicate_error_code, message=duplicate_detail)
            raise HTTPException(status_code=409, detail=duplicate_detail)
        lifecycle.lock_lease = RequestLockLease(
            tenant_id=current_user.tenant_name,
            conversation_id=lock_conversation_id,
            message_id=lock_message_id,
            owner_token=get_request_lock_owner_token(
                tenant_id=current_user.tenant_name,
                conversation_id=lock_conversation_id,
                message_id=lock_message_id,
            ),
        )

    try:
        if stream:
            lifecycle.sse_lease = await acquire_sse_slot_or_503(
                tenant_id=current_user.tenant_name,
                user_id=current_user.user_id,
                acquire=try_acquire_sse_slot,
                release=release_sse_slot,
            )
    except BaseException:
        await lifecycle.release_lock_if_unhanded()
        raise
    return lifecycle


def _require_stream_conversation_run(run_id: str | None, *, surface: str) -> str:
    if isinstance(run_id, str) and run_id:
        return run_id
    raise HTTPException(
        status_code=503,
        detail=f"{surface} streaming is temporarily unavailable because conversation run tracking could not start.",
    )


async def _finish_conversation_run_from_events(
    *,
    events: list[Any],
    conversation_id: str,
    user_id: str,
    run_id: str | None,
    root_call_id: str,
    active_goal_id: str | None = None,
    active_goal_version: int | None = None,
    goal_checkpoint_target: _GoalCheckpointTarget | None = None,
) -> tuple[str, dict[str, Any] | None]:
    final_status, error_info = agent_chat_runtime.derive_run_status_from_events(events, root_call_id=root_call_id)
    await agent_chat_runtime.finish_conversation_run_best_effort(
        run_id=run_id,
        status=final_status,
        error_info=error_info,
    )
    checkpoint_goal_id = goal_checkpoint_target.goal_id if goal_checkpoint_target is not None else active_goal_id
    checkpoint_goal_version = (
        goal_checkpoint_target.goal_version if goal_checkpoint_target is not None else active_goal_version
    )
    await checkpoint_active_goal_after_run_best_effort(
        conversation_id=conversation_id,
        root_call_id=root_call_id,
        status=final_status,
        goal_id=checkpoint_goal_id,
        expected_goal_version=checkpoint_goal_version,
        user_id=user_id,
    )
    return final_status, error_info


def _completed_lock_acquire_succeeded(lock_task: asyncio.Task[Any]) -> bool:
    if not lock_task.done() or lock_task.cancelled():
        return False
    return lock_task.exception() is None


async def _serialized_chat_run(
    *,
    tenant_id: str | None,
    conversation_id: str,
    event_generator: AsyncIterator[Any],
    request_context: RuntimeContext | None = None,
    goal_checkpoint_target: _GoalCheckpointTarget | None = None,
    wait_status_root_call_id: str | None = None,
) -> AsyncIterator[Any]:
    """Hold the per-conversation root-turn mutex for the duration of a /chat run.

    2A's ``serialize_conversation_follow_up`` already serializes follow-up root
    turns against each other, but a live ``/chat`` turn calls ``Agent.run``
    directly without the lock — so a background child→parent wake (a follow-up)
    could rebuild and append root history concurrently with the user's own turn
    and interleave the timeline. Wrapping the run consumption in the same mutex
    closes that gap: a user turn and a follow-up on the same conversation run one
    at a time, while different conversations stay independent.

    This wraps the *consumption* of the run (where history is mutated), not just
    request acceptance, and runs in the detached/shielded execution task — not
    the worker process where completion/child wakes fire — so it never nests a
    follow-up under its own held lock (the serializer is re-entrant-unsafe).
    """
    lock_context = serialize_conversation_follow_up(tenant_id=tenant_id, conversation_id=conversation_id)
    lock_task = asyncio.create_task(
        lock_context.__aenter__(),
        name=f"conversation_follow_up_lock_{conversation_id}",
    )
    lock_entered = False
    try:
        done, _pending = await asyncio.wait(
            {lock_task},
            timeout=_FOLLOW_UP_MUTEX_WAIT_STATUS_AFTER_SECONDS,
        )
        if not done:
            if wait_status_root_call_id is not None:
                yield stream_progress_event(
                    conversation_id=conversation_id,
                    root_call_id=wait_status_root_call_id,
                    phase=_FOLLOW_UP_MUTEX_WAIT_STATUS_PHASE,
                    status=_FOLLOW_UP_MUTEX_WAIT_STATUS,
                )
            await lock_task
        else:
            await lock_task
        lock_entered = True

        async with contextlib.aclosing(event_generator) as guarded:
            if request_context is not None and request_context.goal_mode_active:
                snapshot = await refresh_active_goal_runtime_prompt_block(
                    request_context,
                    conversation_id=conversation_id,
                )
                if goal_checkpoint_target is not None:
                    goal_checkpoint_target.goal_id = snapshot.goal.id if snapshot is not None else None
                    goal_checkpoint_target.goal_version = snapshot.goal.version if snapshot is not None else None
            async for event in guarded:
                yield event
    finally:
        if lock_entered:
            await lock_context.__aexit__(None, None, None)
        else:
            if not lock_task.done():
                lock_task.cancel()
                await asyncio.wait({lock_task})
            if _completed_lock_acquire_succeeded(lock_task):
                await lock_context.__aexit__(None, None, None)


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


async def _execute_non_stream_run(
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
    cancelled_message: str,
    build_response: Callable[[list[Any], str, dict[str, Any] | None], Awaitable[dict[str, Any]]],
    include_trace_phases: bool = False,
    active_goal_id: str | None = None,
    active_goal_version: int | None = None,
    goal_checkpoint_target: _GoalCheckpointTarget | None = None,
    waiting_for_user_event: asyncio.Event | None = None,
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
                waiting_for_user = await agent_chat_runtime.record_conversation_run_event_markers(
                    event=event,
                    conversation_id=conversation_id,
                    user_id=user_id,
                    run_id=run_id,
                )
                if waiting_for_user and waiting_for_user_event is not None:
                    waiting_for_user_event.set()
                yield event

    try:
        # Heartbeat the run row while the agent executes: a shielded run can
        # outlive the staleness threshold, and without the heartbeat
        # stale-run recovery would fail it mid-flight.
        async with agent_chat_runtime.conversation_run_freshness(run_id):
            # Production non-stream responses fail closed; capture mode is only for explicit diagnostics.
            events = await collect_events_to_json(
                _project_run_markers(),
                collection_error_policy="raise",
                include_trace_phases=include_trace_phases,
            )
        final_status, error_info = await _finish_conversation_run_from_events(
            events=events,
            conversation_id=conversation_id,
            user_id=user_id,
            run_id=run_id,
            root_call_id=root_call_id,
            active_goal_id=active_goal_id,
            active_goal_version=active_goal_version,
            goal_checkpoint_target=goal_checkpoint_target,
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
            await agent_chat_runtime.finish_conversation_run_best_effort(
                run_id=run_id,
                status="cancelled",
                error_info=None,
            )
            raise

        error_info = _error_info(exc, root_call_id)
        await agent_chat_runtime.finish_conversation_run_best_effort(
            run_id=run_id,
            status="failed",
            error_info=error_info,
        )
        if persist_error_on_failure:
            await _persist_error_assistant_message(
                conversation_id,
                error_type=error_info["error_type"],
                error_message=error_info["error_message"],
                error_info=error_info,
                root_call_id=root_call_id,
            )
        raise
    finally:
        # LLM work is done; release the dedup lock eagerly so fast-follow
        # retries replay the persisted turn instead of waiting out the TTL.
        if lock_lease is not None:
            try:
                await lock_lease.release()
            except Exception as release_exc:  # noqa: BLE001 — cleanup must not mask the run outcome
                logger.warning(f"Failed to release request lock for non-stream chat {conversation_id}: {release_exc}")


async def _execute_prepared_run(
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
    cancelled_message: str,
    build_non_stream_response: Callable[[list[Any], str, dict[str, Any] | None], Awaitable[dict[str, Any]]],
    detached_description: str,
    build_waiting_for_user_response: Callable[[], Awaitable[dict[str, Any]]] | None = None,
    include_trace_phases: bool = False,
    active_goal_id: str | None = None,
    active_goal_version: int | None = None,
    goal_checkpoint_target: _GoalCheckpointTarget | None = None,
) -> Any:
    """Run an already-prepared agent generator to a terminal HTTP response.

    Shared tail for the chat / direct-tool / direct-sub-agent endpoints once
    each has done its own prep (auth, conversation resolve, agent input,
    ``lifecycle.run_id`` from ``start_conversation_run``). The lifecycle's
    exactly-once lock/slot release is preserved across every exit:

    * **Stream** — hand the generator to the detached SSE consumer, which owns
      the lease (passed through ``lifecycle.lock_lease``) and releases it when
      consumption finishes; ``hand_off()`` flips the lifecycle so the request's
      own ``release_lock_if_unhanded``/``fail`` become no-ops.
    * **Non-stream success** — the shielded run task owns the lease release
      (eagerly, in its ``finally``) and ``hand_off()`` is flipped before the
      shield await so a client disconnect does not strand the lease.
    * **Non-stream client disconnect** — the shielded task keeps running and
      is adopted so it completes, persists, and releases the lease; the
      handler re-raises ``CancelledError`` with the lease already handed off.
    * **Setup failure before hand-off** — control returns to the caller's
      except ladder with the lease still held, where ``fail`` /
      ``release_lock_if_unhanded`` release it exactly once.
    """
    if stream:
        response = await _start_detached_sse_response(
            conversation_id=conversation_id,
            root_call_id=lifecycle.runtime_call_id,
            event_generator=event_generator,
            include_trace_phases=include_trace_phases,
            run_detached=lambda relay: _consume_detached_chat_stream(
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
                active_goal_id=active_goal_id,
                active_goal_version=active_goal_version,
                active_goal_target=goal_checkpoint_target,
            ),
            description=detached_description,
        )
        lifecycle.hand_off()
        return response

    # Consume the agent run in a dedicated task shielded from request
    # cancellation: a client disconnect (e.g. the caller's HTTP timeout) must
    # not cancel the run mid-flight. Explicit cancels are unaffected.
    waiting_for_user_event = asyncio.Event() if build_waiting_for_user_response is not None else None
    execution_task = asyncio.create_task(
        _execute_non_stream_run(
            event_generator=event_generator,
            conversation_id=conversation_id,
            message_id=message_id,
            user_id=user_id,
            tenant_name=tenant_name,
            agent_id=agent_id,
            root_call_id=lifecycle.runtime_call_id,
            run_id=lifecycle.run_id,
            schedule_memory=schedule_memory,
            active_goal_id=active_goal_id,
            active_goal_version=active_goal_version,
            goal_checkpoint_target=goal_checkpoint_target,
            lock_lease=lifecycle.lock_lease,
            persist_error_on_failure=persist_error_on_failure,
            cancelled_message=cancelled_message,
            build_response=build_non_stream_response,
            include_trace_phases=include_trace_phases,
            waiting_for_user_event=waiting_for_user_event,
        ),
        name=f"non_stream_{surface}_{lifecycle.runtime_call_id}",
    )
    lifecycle.hand_off()

    execution_adopted = False

    def _adopt_execution(description: str) -> None:
        nonlocal execution_adopted
        if execution_adopted or execution_task.done():
            return
        execution_adopted = True

        async def _await_execution() -> None:
            await execution_task

        fire_and_forget(_await_execution(), description=description)

    waiting_task: asyncio.Task[bool] | None = None
    try:
        if waiting_for_user_event is not None and build_waiting_for_user_response is not None:
            waiting_task = asyncio.create_task(waiting_for_user_event.wait())
            done, _pending = await asyncio.wait(
                {execution_task, waiting_task},
                return_when=asyncio.FIRST_COMPLETED,
            )
            if execution_task not in done:
                _adopt_execution(f"waiting-for-user non-stream {surface} execution {conversation_id}")
                return await build_waiting_for_user_response()
        return await asyncio.shield(execution_task)
    except asyncio.CancelledError:
        # Client disconnected mid-run. Adopt the still-running task so it
        # completes, persists the run, and drains on shutdown.
        _adopt_execution(f"client-disconnected non-stream {surface} execution {conversation_id}")
        raise
    finally:
        if waiting_task is not None and not waiting_task.done():
            waiting_task.cancel()
            await asyncio.gather(waiting_task, return_exceptions=True)


# --- Context preload ---


@router.post("/context/preload", summary="Preload Current User Context", operation_id="preload_current_user_context")
async def preload_context(
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
):
    """Preload cacheable dynamic blocks for the current user.

    Frontend calls this when the chat page opens so CRM profile, tasks,
    and knowledge-base context data are cached before the first message.
    """
    await _set_request_tool_context(current_user=current_user, credentials=credentials)
    user_settings = await _load_user_settings(current_user.user_id)

    personalization_data = _extract_personalization(user_settings)
    if personalization_data is not None:
        set_personalization(personalization_data)

    # Required for available_<r>s blocks' junction-grant query — without
    # it they short-circuit to "" and the warm cache is empty.
    agent = await require_main_agent()
    if agent._db_agent_id:
        set_agent_id(agent._db_agent_id)
    set_agent_name(agent.name)

    all_db_prompt_blocks = await _with_required_timeout(
        load_db_prompt_blocks(None, include_disabled=True),
        _GATHER_TIMEOUT_CONTEXT_BLOCKS,
        "preload_context_prompt_block_rows",
    )
    root_task = asyncio.create_task(
        _build_prompt_block_sources_for_agent(
            agent,
            prompt_configs={},
            preload_only=True,
            label="preload_context_blocks:MainAgent",
            db_prompt_blocks=all_db_prompt_blocks,
        )
    )
    sub_agent_tasks = [
        asyncio.create_task(
            _build_prompt_block_sources_for_agent(
                sub_agent,
                prompt_configs={},
                preload_only=True,
                label=f"preload_context_blocks:{sub_agent.name}",
                db_prompt_blocks=all_db_prompt_blocks,
            )
        )
        for sub_agent_id, sub_agent in await _load_child_sub_agents(agent)
    ]
    await asyncio.gather(root_task, *sub_agent_tasks)
    return {"status": "ok"}


# =============================================================================
# AGENT EXECUTION
# =============================================================================


@router.post("/{id}/chat")
async def chat_with_agent(
    request: BaseAgentRequest,
    id: str = Path(..., description="The agent ID"),
    current_user: AuthenticatedPrincipal = Security(
        get_current_principal,
        scopes=[MACHINE_AGENT_CHAT_SCOPE],
    ),
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
) -> Any:
    """Execute an agent with the given message (tenant-scoped, user or machine auth)."""
    return await _chat_with_agent_impl(
        request=request,
        id=id,
        current_user=current_user,
        credentials=credentials,
        allow_root_agent_switch=True,
    )


# Smallest output budget the OpenAI Responses API accepts (``max_output_tokens``
# floor). max_tokens=0 — the Anthropic prefill knob — is rejected by OpenAI, but
# the automatic prefix cache is written regardless of output size, so the warm
# request only needs the minimum valid budget. The request returns ``incomplete``
# (no useful output); we never read it.
_OPENAI_PREWARM_MAX_OUTPUT_TOKENS = 16


async def _build_prewarm_request_context(*, user_id: str) -> RuntimeContext:
    """Build the request context that produces the agent-static cacheable prefix.

    Only the inputs ``_build_system_messages`` reads to assemble the agent-static
    base prompt (layer 1) are populated: the user's effective prompt
    configuration and the tenant's registered prompt-block overrides. Per-user
    session context (identity, personalization) and per-turn request-scoped blocks
    (datetime, page, selection) are deliberately left unset — they land *after*
    the cache breakpoint, so excluding them keeps the warmed prefix byte-identical
    to the real turn's cacheable region without fragmenting the cache per user or
    per navigation.
    """
    request_context = RuntimeContext()
    prompt_configs = await _load_prompt_configs(user_id)
    if prompt_configs:
        request_context.prompt_configs = prompt_configs
    all_db_prompt_blocks = await load_db_prompt_blocks(None, include_disabled=True, include_all_dynamic_overrides=False)
    prompt_block_overrides = registered_prompt_block_overrides(all_db_prompt_blocks)
    if prompt_block_overrides:
        request_context.set_prompt_block_overrides(prompt_block_overrides)
    return request_context


@router.post("/{id}/prewarm", status_code=202)
async def prewarm_agent_cache(
    id: str = Path(..., description="The agent ID"),
    current_user: AuthenticatedPrincipal = Security(
        get_current_principal,
        scopes=[MACHINE_AGENT_CHAT_SCOPE],
    ),
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
) -> dict[str, Any]:
    """Pre-warm the provider prompt cache for an agent's stable prefix.

    Fired fire-and-forget by the SPA on chat-input focus. Assembles the *same*
    system message + tool definitions a real chat turn produces for this
    agent/tenant (via the agent's own prompt + tool builders) and schedules one
    near-empty completion that writes the cacheable prefix to the provider cache.
    When the user's first real message arrives moments later it reads the warm
    cache instead of cold-processing the prefix, cutting first-token latency.

    The provider prefill is the multi-second cold cost this feature moves off the
    critical path, so the warm call is scheduled as a background task and the
    request returns ``202 Accepted`` immediately — it never holds the connection
    open for the prefill. Authentication, agent load, model resolution, prefix
    assembly, and the provider-support check all run synchronously so a
    misconfigured request still fails loud to the caller; only the LLM call is
    backgrounded. Warm failures are logged by ``fire_and_forget`` and never
    surfaced to the client (the SPA does not consume the warm result).
    """
    require_user_or_scoped_machine_principal_any(
        current_user,
        required_scopes=(MACHINE_AGENT_CHAT_SCOPE,),
        detail="Machine token is missing required scope for agent chat execution.",
    )
    user_settings, agent = await _init_authenticated_request(
        current_user=current_user,
        credentials=credentials,
        agent_id=id,
    )
    agent._ensure_initialized()
    if agent._db_agent_id:
        set_agent_id(agent._db_agent_id)
    set_agent_name(agent.name)

    # Resolve the model from the same validated user-settings contract used by
    # a real first turn. The SPA must warm with — and then send — the same model
    # for the prefixes to match.
    requested_model = user_settings["model"]["selectedModel"]
    tenant_id = get_tenant_id()
    resolved = await resolve_tenant_model(tenant_id, requested_model, allow_fallback=True)
    target_model = resolved.model
    provider = extract_provider(target_model, default=None)

    request_context = await _build_prewarm_request_context(user_id=current_user.user_id)
    system_messages = agent._build_system_messages(request_context=request_context)
    tools = agent._resolve_selected_tool_definitions(None, request_context=request_context)
    # The single user message sits after the cache breakpoint; its content is
    # irrelevant to the warmed prefix. Any non-whitespace placeholder works.
    warm_messages = [*system_messages, {"role": "user", "content": "."}]
    temperature = agent.config.llm_config["temperature"]

    if provider == "anthropic":
        # max_tokens=0 prefills and writes the system+tools cache, returning
        # empty content. Anthropic's cache is content-addressed; pass an explicit
        # no-reasoning override so default chat thinking is not applied to the
        # cache-write request.
        # Toggling thinking does not invalidate the tools+system cache tier, so
        # the real turn's adaptive thinking still reads this warmed prefix.
        warm_coro = agent.llm_service.create_chat_completion(
            messages=warm_messages,
            model=target_model,
            temperature=temperature,
            stream=False,
            tools=tools,
            tool_choice="auto",
            max_tokens=0,
            reasoning_effort="none",
            tenant_id=tenant_id,
            _resolved_model=resolved,
        )
    elif provider == "openai":
        # OpenAI goes through the Responses API on the real chat path, so the
        # warm must too — the Responses-API prefix differs from the
        # chat-completions one and writes a separate cache. The prompt cache key
        # is scoped by tenant/model/agent, matching the real turn's prefix.
        warm_coro = agent.llm_service.create_response(
            messages=warm_messages,
            model=target_model,
            temperature=temperature,
            stream=False,
            tools=tools,
            tool_choice="auto",
            max_tokens=_OPENAI_PREWARM_MAX_OUTPUT_TOKENS,
            tenant_id=tenant_id,
        )
    else:
        # Fail loud — no silent fallback. A provider we haven't validated a warm
        # parameterization for would either error opaquely or warm nothing.
        raise HTTPException(
            status_code=400,
            detail=f"Prompt-cache pre-warming is not supported for provider '{provider}' (model '{target_model}').",
        )

    # Background the prefill (bounded by the LLM service's request timeout) and
    # return immediately — the warm must never hold the HTTP request open for
    # the cold prefill it exists to hide. ``fire_and_forget`` keeps a strong task
    # reference and logs any failure.
    fire_and_forget(warm_coro, description=f"prompt_cache_prewarm:{agent.name}:{target_model}")
    return {"status": "scheduled", "model": target_model}


async def _chat_with_agent_impl(
    *,
    request: BaseAgentRequest,
    id: str,
    current_user: AuthenticatedPrincipal,
    credentials: HTTPAuthorizationCredentials | None,
    machine_scope_overrides: tuple[str, ...] | None = None,
    eval_fixture_set: str | None = None,
    allow_root_agent_switch: bool = False,
) -> Any:
    """Execute an agent with the given message (tenant-scoped, user or machine auth).

    User tokens propagate to downstream tools; machine principals run
    with tenant/user context only and use internal proxy auth where
    supported.
    """
    preflight_started_at = time.perf_counter()
    _persisted_conversation_id: str | None = None
    lifecycle = _ExecutionLifecycle(tenant_name=current_user.tenant_name)
    chat_setup_tasks: list[asyncio.Task[Any]] = []
    if eval_fixture_set is not None:
        require_scoped_machine_principal(
            current_user,
            required_scope=MACHINE_EVAL_CHAT_SCOPE,
            detail="Fixture-backed evaluation requires machine eval chat scope.",
        )
    try:
        accepted_machine_scopes = (MACHINE_AGENT_CHAT_SCOPE, *(machine_scope_overrides or ()))
        require_user_or_scoped_machine_principal_any(
            current_user,
            required_scopes=accepted_machine_scopes,
            detail="Machine token is missing required scope for agent chat execution.",
        )
        # Dedup lock first — reject duplicates before any expensive DB work.
        # ``message_id`` is always client-supplied, so even a first message (no
        # continuation token) is deduped: continuations key on their real
        # conversation id, first messages key on the new-thread namespace per
        # tenant. Without this a retried first message would skip the lock and
        # create a second conversation + double-bill.
        requested_conversation_id, message_id = extract_client_continuation_ids(request)
        request_lock_ttl_sec = DEFAULT_SSE_CONNECTION_TIMEOUT if request.stream else NON_STREAM_REQUEST_LOCK_TTL_SEC
        lifecycle = await _acquire_request_lock_and_slot(
            current_user=current_user,
            stream=request.stream,
            lock_conversation_id=_chat_request_lock_conversation_id(
                requested_conversation_id,
                user_id=current_user.user_id,
                agent_id=id,
            ),
            lock_message_id=message_id,
            lock_ttl_sec=request_lock_ttl_sec,
            duplicate_detail=(
                "Duplicate request: a previous chat submission with this "
                "message_id is still processing. Wait for it to complete or "
                "fetch the conversation state via "
                "GET /api/v1/conversations/{conversation_id}/stream."
            ),
            duplicate_error_code=ERROR_CODE_DUPLICATE_IN_FLIGHT,
        )

        with fixture_eval_tool_catalog_scope(eval_fixture_set):
            user_settings, agent = await _init_authenticated_request(
                current_user=current_user,
                credentials=credentials,
                agent_id=id,
            )
        user_settings = merge_runtime_effective_settings(user_settings, current_user)
        apply_runtime_effective_resources_to_request(request, current_user)

        # Apply DB-stored user defaults; validate model against the registry
        # so a stale persisted value doesn't produce opaque LLM errors.
        _apply_user_setting_defaults(request, user_settings, include_model=True)

        # User identity context must be set before the parallel gather below
        # — the about_user block reads it during prompt assembly. It is always
        # provided; each agent's block assignment decides whether it renders.
        personalization_data = _extract_personalization(user_settings)
        if personalization_data is not None:
            set_personalization(personalization_data)
        set_memory_policy(request.memory_policy.model_dump() if request.memory_policy else None)

        # Required for the available_<r>s prompt blocks to resolve their
        # junction-grant query during the pre-LLM gather; without it the
        # LLM never sees the agent's skill/artifact/KB catalog. Pair with
        # ``set_agent_name`` so any LLM call made during the gather (e.g.
        # a prompt block that runs an LLM completion) attributes to this
        # agent — Agent.run will overwrite both at turn entry, but the
        # gather happens first.
        if agent._db_agent_id:
            set_agent_id(agent._db_agent_id)
        set_agent_name(agent.name)
        agent_db_id = _resolve_agent_db_id(agent, id)

        # Per-call allowlist — narrows the catalog rendering.
        if request.skills is not None:
            set_skills(request.skills)
        if request.artifacts is not None:
            set_artifacts(request.artifacts)

        async def _resolve_allowed_kb_ids() -> Any:
            return await resolve_requested_agent_knowledge_base_scope(
                db=await get_database() if request.knowledge_bases else None,
                agent_db_id=agent._db_agent_id,
                agent_name=agent.name,
                requested_kb_ids=request.knowledge_bases,
                current_user=current_user,
            )

        allowed_kb_ids_task = asyncio.create_task(_resolve_allowed_kb_ids())
        artifact_types_task = asyncio.create_task(prime_tenant_artifact_types_best_effort(current_user.tenant_name))
        chat_setup_tasks = [allowed_kb_ids_task, artifact_types_task]

        allowed_kb_ids: list[str] | None = None
        if request.knowledge_bases:
            # Non-empty KB selections can fail authorization; preserve the
            # contract that denied KBs reject before conversation access or
            # creation. Omitted/empty selections cannot deny and continue to
            # overlap with conversation resolution below.
            allowed_kb_ids = await allowed_kb_ids_task
            set_knowledge_bases(allowed_kb_ids)

        # Prime per-tenant artifact-type cache so streaming middleware
        # buffers tenant-created XML tags. It is independent of conversation
        # resolution and prompt-context assembly, so it runs in parallel and
        # is awaited before the agent stream can be consumed.

        (
            conv_metadata,
            origin_type,
            origin_id,
            origin_metadata,
            access_grants,
            context_refs,
        ) = _conversation_creation_payload_from_request(
            request,
            default_origin_type="user_chat",
            default_surface="playground",
        )
        tool_preflight = _ToolPreflightState()
        # A fresh thread cannot have a goal, so reject invalid tool controls before creating it.
        # Continuations wait for the serialized goal snapshot below.
        if requested_conversation_id is None and origin_id is None and _request_needs_tool_validation(request):
            await _prepare_tool_preflight(
                None,
                state=tool_preflight,
                tool_catalog=agent,
                request=request,
                current_user=current_user,
                surface="chat",
            )

        origin_sync_pending = False
        if requested_conversation_id is None and origin_id is not None:
            before_origin_create: Callable[[], Awaitable[None]] | None = None
            if _request_needs_tool_validation(request):

                async def prepare_before_origin_create() -> None:
                    await _prepare_tool_preflight(
                        None,
                        state=tool_preflight,
                        tool_catalog=agent,
                        request=request,
                        current_user=current_user,
                        surface="chat",
                    )

                before_origin_create = prepare_before_origin_create

            resolve_result = await _resolve_origin_conversation_before_sync(
                current_user=current_user,
                agent_id=agent_db_id,
                title=request.title or "New Conversation",
                metadata=conv_metadata,
                origin_type=origin_type,
                origin_id=origin_id,
                origin_metadata=origin_metadata,
                access_grants=access_grants,
                context_refs=context_refs,
                allow_root_agent_switch=allow_root_agent_switch,
                before_origin_create=before_origin_create,
            )
            origin_sync_pending = _stage_existing_origin_sync(
                resolve_result,
                state=tool_preflight,
            )
        else:
            resolve_result = await _resolve_or_create_conversation(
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
            )
        is_new_conversation = resolve_result.was_created
        conversation = resolve_result.conversation
        conversation_id = conversation.id
        previous_agent_id = getattr(conversation, "agent_id", None)
        root_agent_switch_requested = (
            not is_new_conversation and allow_root_agent_switch and previous_agent_id != agent_db_id
        )
        # Detailed debug capture (phase-trace rows + durable LLM request
        # snapshots) is opt-in: only for Agent Lab child lanes or when the
        # request explicitly asks for it. The same effective flag propagates to
        # the snapshot recorder at the LLM choke point via the request-scoped
        # contextvar, which the detached run + sub-agent tasks inherit.
        persist_trace_phases = is_agent_lab_child_conversation(conversation) or request.debug
        request_debug_capture.set(persist_trace_phases)
        tag_span("conversation_id", conversation_id)
        # A just-created conversation cannot already hold this turn's part, so
        # skip the two guaranteed-miss dedup queries (get_conversation_part +
        # list_runs) on its TTFT-critical first turn. The continuation-path
        # check is not moved behind the accepted event: the upfront hit returns
        # a direct replay/recovery response via _existing_chat_turn_response,
        # whose shape differs from the background _recover_duplicate_detached_stream
        # relay path — deferring it would change the duplicate-response contract.
        if not is_new_conversation and not request.regenerate_after_user_part_id and not root_agent_switch_requested:
            existing_response = await _existing_chat_response_payload(conversation_id, message_id)
            if existing_response is not None:
                await _cancel_and_drain_tasks(chat_setup_tasks)
                response = await _existing_chat_turn_response(
                    existing_response=existing_response,
                    stream=request.stream,
                    lock_lease=lifecycle.lock_lease,
                )
                lifecycle.hand_off()
                return response

        # Existing conversations serialize normally. Origin-keyed creators also
        # serialize because a unique-key race can resolve two fresh requests to
        # the same row; only non-origin fresh conversations skip this guard.
        if _request_needs_conversation_turn_serialization(
            request,
            is_new_conversation=is_new_conversation,
            origin_id=origin_id,
        ):
            await _guard_conversation_turn_serialization(
                lifecycle=lifecycle,
                current_user=current_user,
                conversation_id=conversation_id,
                lock_ttl_sec=request_lock_ttl_sec,
            )

        # Only tool-control requests need goal visibility before stream acceptance.
        # Ordinary turns keep the goal read on the detached preparation path.
        await _complete_tool_preflight_and_origin_sync(
            conversation,
            state=tool_preflight,
            tool_catalog=agent,
            request=request,
            current_user=current_user,
            surface="chat",
            origin_sync_pending=origin_sync_pending,
            access_grants=access_grants,
            context_refs=context_refs,
            managed_access_grant_sources=_managed_access_grant_sources_for_request(request),
        )

        if not request.knowledge_bases and not request.stream:
            allowed_kb_ids = await allowed_kb_ids_task
            if allowed_kb_ids is not None:
                set_knowledge_bases(allowed_kb_ids)

        validate_applied_chat_configuration_changes(
            request=request,
            previous_agent_id=previous_agent_id,
            target_agent_id=agent_db_id,
            root_agent_switch_requested=root_agent_switch_requested,
        )

        # A selector change made on the welcome screen is applied when this
        # first turn creates its conversation. Persist it immediately while
        # keeping the draft preview out of the timeline until a turn exists.
        if is_new_conversation:
            await persist_applied_chat_configuration_changes_best_effort(
                request=request,
                conversation_id=conversation_id,
                message_id=message_id,
                target_agent=agent,
                persist_root_agent=True,
                persist_model=False,
            )

        # Persist a root-agent change only after request-level validation has
        # succeeded. A failed tool/goal/KB preflight must not retarget the
        # conversation for a turn that never ran.
        if not is_new_conversation and allow_root_agent_switch:
            conversation = await _switch_conversation_agent_for_turn(
                conversation,
                agent_id=agent_db_id,
                agent_name=agent.name,
            )
            if root_agent_switch_requested:
                # A switch is an explicit execution-boundary change. Rebuild
                # this worker's target-agent prompt snapshot so stale-while-
                # revalidate entries from an earlier turn cannot hide current
                # artifacts, skills, KBs, memory, or prompt configuration.
                prompt_block_registry.invalidate_agent_cache(
                    tenant_id=current_user.tenant_name,
                    agent_name=agent.name,
                )
                await persist_applied_chat_configuration_changes_best_effort(
                    request=request,
                    conversation_id=conversation_id,
                    message_id=message_id,
                    target_agent=agent,
                    persist_root_agent=True,
                    persist_model=False,
                )

        if request.stream:
            runtime_call_id = _runtime_call_id(request, "agent")
            lifecycle.runtime_call_id = runtime_call_id
            background_lock_lease = lifecycle.lock_lease

            async def _run_stream_after_accepted(relay: _DetachedSseRelay) -> None:
                conversation_run_id: str | None = None
                conversation_run_task: asyncio.Task[str] | None = None
                consume_started = False

                async def _publish_preparation_progress(phase: str, status: str) -> None:
                    await relay.publish(
                        stream_progress_event(
                            conversation_id=conversation_id,
                            root_call_id=runtime_call_id,
                            parent_call_id=None,
                            phase=f"prep_{phase}",
                            status=status,
                        )
                    )

                try:
                    await _ensure_runtime_call_id_available(runtime_call_id)
                    conversation_run_task = asyncio.create_task(
                        agent_chat_runtime.start_conversation_run(
                            conversation_id=conversation_id,
                            message_id=message_id,
                            root_call_id=runtime_call_id,
                            user_id=current_user.user_id,
                            agent_id=agent_db_id,
                            stream=True,
                            origin_type=origin_type,
                            client_call_id=request.call_id,
                        ),
                        name=f"chat_start_conversation_run:{conversation_id}:{runtime_call_id}",
                    )
                    background_allowed_kb_ids = allowed_kb_ids
                    if not request.knowledge_bases:
                        background_allowed_kb_ids = await allowed_kb_ids_task
                        if background_allowed_kb_ids is not None:
                            set_knowledge_bases(background_allowed_kb_ids)
                    prepared_run = await _prepare_agent_chat_run(
                        request=request,
                        current_user=current_user,
                        agent=agent,
                        request_agent_id=id,
                        agent_db_id=agent_db_id,
                        user_settings=user_settings,
                        allowed_kb_ids=background_allowed_kb_ids,
                        conversation=conversation,
                        conversation_id=conversation_id,
                        prepared_active_goal=tool_preflight.prepared_active_goal,
                        message_id=message_id,
                        is_new_conversation=is_new_conversation,
                        origin_type=origin_type,
                        origin_metadata=origin_metadata,
                        root_call_id=runtime_call_id,
                        preparation_progress_callback=_publish_preparation_progress,
                        preflight_started_at=preflight_started_at,
                        eval_fixture_set=eval_fixture_set,
                    )
                    await persist_applied_chat_configuration_changes_best_effort(
                        request=request,
                        conversation_id=conversation_id,
                        message_id=message_id,
                        target_agent=agent,
                        persist_root_agent=False,
                        persist_model=True,
                    )
                    await artifact_types_task
                    if tool_preflight.approval_policy_context is not None:
                        prepared_run.request_context.tool_approval_policies = tool_preflight.approval_policy_context
                    if prepared_run.should_auto_title and _conversation_needs_auto_title(conversation):
                        fire_and_forget(
                            _generate_title_background(conversation_id, prepared_run.capability_query),
                            description="generate conversation title",
                        )
                    kwargs = _build_runtime_kwargs(
                        request,
                        user_id=current_user.user_id,
                        include_capability_overrides=True,
                        include_llm_overrides=True,
                    )
                    conversation_run_id = await conversation_run_task
                    conversation_run_id = _require_stream_conversation_run(
                        conversation_run_id,
                        surface="Agent chat",
                    )
                    # Run row now exists — the in-flight-run query gates further
                    # submits, so drop the conversation-turn lock for the next
                    # legitimate turn instead of holding it for the run.
                    await lifecycle.release_conversation_turn_lock()
                    # The accepted event was published before the run row
                    # existed, so relay the run id now that it does — clients
                    # need it to target /cancel/run/{run_id}.
                    await relay.publish(
                        stream_run_started_event(
                            conversation_id=conversation_id,
                            root_call_id=runtime_call_id,
                            conversation_run_id=conversation_run_id,
                        )
                    )
                    guardrail_execution_plan = await prepare_prompt_guardrails(
                        tenant=current_user.tenant_name,
                        user_id=current_user.user_id,
                        agent_id=agent._db_agent_id,
                        conversation_id=conversation_id,
                        message_id=message_id,
                        root_call_id=runtime_call_id,
                        run_id=conversation_run_id,
                        user_text=request.message,
                        target_user_seq=prepared_run.initial_seq - 1,
                        target_assistant_seq=prepared_run.initial_seq,
                        model_policy_overlay=runtime_model_policy_overlay(current_user),
                    )
                    dispatch_ms = _record_agent_run_dispatch_latency(
                        prepared_run.request_context,
                        request_started_at=preflight_started_at,
                    )
                    logger.info(
                        f"[Latency] chat request_to_agent_run_ms={dispatch_ms:.1f} "
                        f"conversation_id={conversation_id} root_call_id={runtime_call_id}"
                    )
                    event_generator = agent.run(
                        input=prepared_run.agent_input,
                        stream=True,
                        verbose=request.verbose,
                        call_id=runtime_call_id,
                        conversation_id=conversation_id,
                        message_id=message_id,
                        conversation_history=prepared_run.conversation_history,
                        request_context=prepared_run.request_context,
                        initial_seq=prepared_run.initial_seq,
                        user_turn_started_at=prepared_run.user_turn_started_at,
                        persist_trace_phases=persist_trace_phases,
                        history_preloaded=True,
                        preloaded_last_response=prepared_run.preloaded_last_response,
                        last_response_prechecked=True,
                        allow_background_cold_start_summary=True,
                        guardrail_execution_plan=guardrail_execution_plan,
                        prompt_background_job_scheduled=True,
                        guardrail_run_id=conversation_run_id,
                        **kwargs,
                    )
                    consume_started = True
                    goal_checkpoint_target = _GoalCheckpointTarget(
                        prepared_run.active_goal_id,
                        prepared_run.active_goal_version,
                    )
                    await _consume_detached_chat_stream(
                        event_generator=_serialized_chat_run(
                            tenant_id=current_user.tenant_name,
                            conversation_id=conversation_id,
                            event_generator=event_generator,
                            request_context=prepared_run.request_context,
                            goal_checkpoint_target=goal_checkpoint_target,
                            wait_status_root_call_id=runtime_call_id,
                        ),
                        relay=relay,
                        conversation_id=conversation_id,
                        user_id=current_user.user_id,
                        tenant_name=current_user.tenant_name,
                        agent_id=agent._db_agent_id,
                        root_call_id=runtime_call_id,
                        lock_lease=background_lock_lease,
                        conversation_run_id=conversation_run_id,
                        schedule_memory=prepared_run.schedule_memory,
                        active_goal_id=prepared_run.active_goal_id,
                        active_goal_version=prepared_run.active_goal_version,
                        active_goal_target=goal_checkpoint_target,
                    )
                except BaseException as exc:
                    if consume_started:
                        raise
                    # Preflight failed before (or while) the run row was created;
                    # free the conversation-turn lock so the retry isn't blocked.
                    await lifecycle.release_conversation_turn_lock()
                    await _cancel_and_drain_tasks(chat_setup_tasks)
                    if isinstance(exc, asyncio.CancelledError):
                        if conversation_run_task is not None and not conversation_run_task.done():
                            conversation_run_task.cancel()
                        if conversation_run_task is not None:
                            with contextlib.suppress(asyncio.CancelledError):
                                await conversation_run_task
                        raise
                    if conversation_run_task is not None and conversation_run_id is None:
                        try:
                            conversation_run_id = await conversation_run_task
                        except asyncio.CancelledError:
                            conversation_run_id = None
                            logger.warning(
                                f"Conversation run creation was cancelled during failed stream preflight "
                                f"conversation_id={conversation_id} root_call_id={runtime_call_id}"
                            )
                        except Exception as run_exc:  # noqa: BLE001 - preserve the original preflight failure
                            conversation_run_id = None
                            logger.warning(
                                f"Failed to create conversation run during failed stream preflight "
                                f"conversation_id={conversation_id} root_call_id={runtime_call_id}: {run_exc}"
                            )
                    if isinstance(exc, HTTPException) and _is_duplicate_user_message_error(exc):
                        duplicate_run_finalized = False
                        if conversation_run_id is not None:
                            await agent_chat_runtime.finish_conversation_run_best_effort(
                                run_id=conversation_run_id,
                                status="failed",
                                error_info=_error_info(exc, runtime_call_id),
                            )
                            duplicate_run_finalized = True
                        recovered = await _recover_duplicate_detached_stream(
                            relay=relay,
                            conversation_id=conversation_id,
                            message_id=message_id,
                            root_call_id=runtime_call_id,
                            lock_lease=background_lock_lease,
                        )
                        if recovered:
                            return
                        if duplicate_run_finalized:
                            conversation_run_id = None
                    await _fail_preflight_detached_stream(
                        relay=relay,
                        conversation_id=conversation_id,
                        root_call_id=runtime_call_id,
                        lock_lease=background_lock_lease,
                        conversation_run_id=conversation_run_id,
                        exc=exc,
                    )
                    if isinstance(exc, asyncio.CancelledError):
                        raise

            response = await _start_detached_sse_response(
                conversation_id=conversation_id,
                root_call_id=runtime_call_id,
                accepted_event=stream_accepted_event(
                    conversation_id=conversation_id,
                    message_id=message_id,
                    root_call_id=runtime_call_id,
                    conversation_run_id=None,
                ),
                run_detached=_run_stream_after_accepted,
                description=f"detached chat execution {conversation_id}",
                include_trace_phases=request.debug,
            )
            lifecycle.hand_off()
            return response

        # Parallel pre-LLM setup — history, attachments, entities, KB search,
        # and dynamic blocks are all independent. The conversation row is
        # resolved up-front because everything downstream needs its id.
        lifecycle.runtime_call_id = _runtime_call_id(request, "agent")
        await _ensure_runtime_call_id_available(lifecycle.runtime_call_id)
        conversation_run_task = asyncio.create_task(
            agent_chat_runtime.start_conversation_run_best_effort(
                conversation_id=conversation_id,
                message_id=message_id,
                root_call_id=lifecycle.runtime_call_id,
                user_id=current_user.user_id,
                agent_id=agent_db_id,
                stream=False,
                origin_type=origin_type,
                client_call_id=request.call_id,
            ),
            name=f"chat_start_conversation_run:{conversation_id}:{lifecycle.runtime_call_id}",
        )

        async def _assign_non_stream_run_id_after_preflight_failure(exc: BaseException) -> None:
            try:
                lifecycle.run_id = await conversation_run_task
            except Exception as run_exc:  # noqa: BLE001 - preserve the original preflight failure
                lifecycle.run_id = None
                logger.warning(
                    f"Failed to create conversation run during failed chat preflight "
                    f"conversation_id={conversation_id} root_call_id={lifecycle.runtime_call_id}: {run_exc}; "
                    f"original_error={type(exc).__name__}: {exc}"
                )

        try:
            prepared_run = await _prepare_agent_chat_run(
                request=request,
                current_user=current_user,
                agent=agent,
                request_agent_id=id,
                agent_db_id=agent_db_id,
                user_settings=user_settings,
                allowed_kb_ids=allowed_kb_ids,
                conversation=conversation,
                conversation_id=conversation_id,
                prepared_active_goal=tool_preflight.prepared_active_goal,
                message_id=message_id,
                is_new_conversation=is_new_conversation,
                origin_type=origin_type,
                origin_metadata=origin_metadata,
                root_call_id=lifecycle.runtime_call_id,
                preflight_started_at=preflight_started_at,
                eval_fixture_set=eval_fixture_set,
            )
            await persist_applied_chat_configuration_changes_best_effort(
                request=request,
                conversation_id=conversation_id,
                message_id=message_id,
                target_agent=agent,
                persist_root_agent=False,
                persist_model=True,
            )
        except HTTPException as exc:
            await _assign_non_stream_run_id_after_preflight_failure(exc)
            if request.regenerate_after_user_part_id or not _is_duplicate_user_message_error(exc):
                await lifecycle.fail(status="failed", error_info=_error_info(exc, lifecycle.runtime_call_id))
                raise
            if root_agent_switch_requested:
                await lifecycle.fail(status="failed", error_info=_error_info(exc, lifecycle.runtime_call_id))
                raise
            existing_response = await _existing_chat_response_payload(conversation_id, message_id)
            if existing_response is None:
                await lifecycle.fail(status="failed", error_info=_error_info(exc, lifecycle.runtime_call_id))
                raise
            await lifecycle.fail(status="failed", error_info=_error_info(exc, lifecycle.runtime_call_id))
            await lifecycle.release_conversation_turn_lock()
            await _cancel_and_drain_tasks(chat_setup_tasks)
            response = await _existing_chat_turn_response(
                existing_response=existing_response,
                stream=request.stream,
                lock_lease=lifecycle.lock_lease,
            )
            lifecycle.hand_off()
            return response
        except asyncio.CancelledError:
            conversation_run_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await conversation_run_task
            raise
        except Exception as exc:
            await _assign_non_stream_run_id_after_preflight_failure(exc)
            raise
        await artifact_types_task
        if tool_preflight.approval_policy_context is not None:
            prepared_run.request_context.tool_approval_policies = tool_preflight.approval_policy_context
        _persisted_conversation_id = conversation_id

        kwargs = _build_runtime_kwargs(
            request,
            user_id=current_user.user_id,
            include_capability_overrides=True,
            include_llm_overrides=True,
        )
        lifecycle.run_id = await conversation_run_task
        # Run row exists (or run tracking is down and this turn proceeds
        # anyway); either way the check-then-create window is closed, so free
        # the conversation-turn lock for the next legitimate turn.
        await lifecycle.release_conversation_turn_lock()
        guardrail_execution_plan = await prepare_prompt_guardrails(
            tenant=current_user.tenant_name,
            user_id=current_user.user_id,
            agent_id=agent._db_agent_id,
            conversation_id=conversation_id,
            message_id=message_id,
            root_call_id=lifecycle.runtime_call_id,
            run_id=lifecycle.run_id,
            user_text=request.message,
            target_user_seq=prepared_run.initial_seq - 1,
            target_assistant_seq=prepared_run.initial_seq,
            model_policy_overlay=runtime_model_policy_overlay(current_user),
        )
        dispatch_ms = _record_agent_run_dispatch_latency(
            prepared_run.request_context,
            request_started_at=preflight_started_at,
        )
        logger.info(
            f"[Latency] chat request_to_agent_run_ms={dispatch_ms:.1f} "
            f"conversation_id={conversation_id} root_call_id={lifecycle.runtime_call_id}"
        )
        event_generator = agent.run(
            input=prepared_run.agent_input,
            stream=False,
            verbose=request.verbose,
            call_id=lifecycle.runtime_call_id,
            conversation_id=conversation_id,
            # Pass the persisted user message part ID so downstream tools can
            # attribute artifact writes/updates to the originating request.
            message_id=message_id,
            conversation_history=prepared_run.conversation_history,
            request_context=prepared_run.request_context,
            initial_seq=prepared_run.initial_seq,
            user_turn_started_at=prepared_run.user_turn_started_at,
            persist_trace_phases=persist_trace_phases,
            history_preloaded=True,
            # Skip ResponseChainManager's DB lookup — already loaded the
            # conversation row above for checkpoint windowing.
            preloaded_last_response=prepared_run.preloaded_last_response,
            last_response_prechecked=True,
            allow_background_cold_start_summary=True,
            guardrail_execution_plan=guardrail_execution_plan,
            prompt_background_job_scheduled=True,
            guardrail_run_id=lifecycle.run_id,
            **kwargs,
        )

        if prepared_run.should_auto_title and _conversation_needs_auto_title(conversation):
            fire_and_forget(
                _generate_title_background(conversation_id, prepared_run.capability_query),
                description="generate conversation title",
            )

        async def _build_chat_response(
            events: list[Any], final_status: str, error_info: dict[str, Any] | None
        ) -> dict[str, Any]:
            return await _chat_response_payload(
                events=events,
                conversation_id=conversation_id,
                message_id=message_id,
                root_call_id=lifecycle.runtime_call_id,
                run_status=final_status,
                error_info=error_info,
                origin_metadata=origin_metadata,
            )

        async def _build_waiting_for_user_response() -> dict[str, Any]:
            response = await _existing_chat_response_payload(conversation_id, message_id)
            if response is None:
                raise RuntimeError(
                    f"Accepted chat turn is missing its persisted response "
                    f"(conversation_id={conversation_id}, message_id={message_id})"
                )
            return response

        goal_checkpoint_target = _GoalCheckpointTarget(
            prepared_run.active_goal_id,
            prepared_run.active_goal_version,
        )
        return await _execute_prepared_run(
            lifecycle=lifecycle,
            conversation_id=conversation_id,
            message_id=message_id,
            user_id=current_user.user_id,
            tenant_name=current_user.tenant_name,
            agent_id=agent._db_agent_id,
            stream=False,
            surface="chat",
            event_generator=_serialized_chat_run(
                tenant_id=current_user.tenant_name,
                conversation_id=conversation_id,
                event_generator=event_generator,
                request_context=prepared_run.request_context,
                goal_checkpoint_target=goal_checkpoint_target,
            ),
            schedule_memory=prepared_run.schedule_memory,
            persist_error_on_failure=True,
            cancelled_message="Agent chat request was cancelled.",
            build_non_stream_response=_build_chat_response,
            detached_description=f"detached chat execution {conversation_id}",
            build_waiting_for_user_response=(
                _build_waiting_for_user_response if prepared_run.request_context.automated else None
            ),
            include_trace_phases=request.debug,
            active_goal_id=prepared_run.active_goal_id,
            active_goal_version=prepared_run.active_goal_version,
            goal_checkpoint_target=goal_checkpoint_target,
        )

    except asyncio.CancelledError:
        await _cancel_and_drain_tasks(chat_setup_tasks)
        await lifecycle.release_lock_if_unhanded()
        # After handoff the run outlives this request: the detached consumer
        # (stream) or the shielded execution task (non-stream) owns
        # finalization, so a client disconnect must not mark it cancelled.
        await lifecycle.fail(
            status="cancelled",
            error_info=None,
        )
        raise
    except HTTPException as http_exc:
        await _cancel_and_drain_tasks(chat_setup_tasks)
        http_error_info = _error_info(http_exc, lifecycle.runtime_call_id)
        # Release critical capacity guards before best-effort persistence:
        # cancellation during the persistence awaits must not strand the lock
        # or SSE slot until TTL.
        await lifecycle.release_lock_if_unhanded()
        await lifecycle.fail(status="failed", error_info=http_error_info)
        if _persisted_conversation_id and not lifecycle.handed_off:
            await _persist_error_assistant_message(
                _persisted_conversation_id,
                error_type=type(http_exc).__name__,
                error_message=_http_exception_message(http_exc),
                error_info=http_error_info,
                root_call_id=lifecycle.runtime_call_id,
            )
        raise
    except HistoryBudgetExceeded as exc:
        await _cancel_and_drain_tasks(chat_setup_tasks)
        # Surface as 413 Payload Too Large rather than a generic 500 so callers
        # can distinguish "the model can't fit one message" from a server bug.
        detail = _history_budget_error_detail(exc)
        history_error_info = _error_info(exc, lifecycle.runtime_call_id)
        await lifecycle.release_lock_if_unhanded()
        await lifecycle.fail(status="failed", error_info=history_error_info)
        if _persisted_conversation_id and not lifecycle.handed_off:
            await _persist_error_assistant_message(
                _persisted_conversation_id,
                error_type="HistoryBudgetExceeded",
                error_message=detail,
                error_info=history_error_info,
                root_call_id=lifecycle.runtime_call_id,
            )
        raise HTTPException(status_code=413, detail=detail) from exc
    except Exception as e:
        await _cancel_and_drain_tasks(chat_setup_tasks)
        logger.exception("Error chatting with agent")
        internal_error_info = _error_info(e, lifecycle.runtime_call_id)
        await lifecycle.release_lock_if_unhanded()
        await lifecycle.fail(status="failed", error_info=internal_error_info)
        if _persisted_conversation_id and not lifecycle.handed_off:
            await _persist_error_assistant_message(
                _persisted_conversation_id,
                error_type=type(e).__name__,
                error_message=str(e),
                error_info=internal_error_info,
                root_call_id=lifecycle.runtime_call_id,
            )
        raise HTTPException(status_code=500, detail="Internal error") from e
