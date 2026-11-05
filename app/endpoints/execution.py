# pyright: reportArgumentType=false
"""
Agent Execution Endpoints.

This module contains endpoints for executing agents, tools, and sub-agents
"""

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
import contextlib
import copy
from dataclasses import dataclass, replace
from datetime import datetime, timezone
import functools
import hashlib
import json
import time
from typing import Any, NamedTuple, Protocol
from uuid import uuid4
from weakref import WeakKeyDictionary

from fastapi import APIRouter, Depends, HTTPException, Path, Security
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials
from starlette.requests import Request as StarletteRequest

from app.endpoints.cancellation import cancel_active_runs_for_conversation
from app.endpoints.chat_configuration_events import (
    persist_applied_chat_configuration_changes_best_effort,
    validate_applied_chat_configuration_changes,
)
from app.endpoints.chat_preparation import (
    AdmittedChatInput,
    ChatRunPreparation,
    _cancel_and_drain_tasks,
    _prepare_active_goal_review_target,
    _prepare_agent_chat_run,
    _PreparedActiveGoal,
    admit_agent_chat_input,
    admit_failed_chat_turn_retry,
    refresh_goal_mode_for_turn,
    validate_regenerate_target,
)
from app.endpoints.conversation_title_generation import log_title_generation_error, refresh_title_background
from app.endpoints.conversations import _generate_title_background
from app.endpoints.detached_stream import (
    _cancel_preflight_detached_stream,
    _consume_detached_chat_stream,
    _detached_stream_error_payload,
    _DetachedSseRelay,
    _fail_preflight_detached_stream,
    _recover_duplicate_detached_stream,
    _start_detached_sse_response,
)
from app.endpoints.execution_principal import get_execution_principal
from app.endpoints.failed_turn_retry import (
    accepted_chat_request,
    accepted_execution_request,
    authorize_retry_resources,
    failed_turn_retry_http_error,
)
from app.endpoints.knowledge_base_scope import (
    bind_knowledge_base_scope_authority,
    resolve_requested_agent_knowledge_base_scope,
)
from app.endpoints.principal_guards import (
    MACHINE_AGENT_CHAT_SCOPE,
    require_user_or_scoped_machine_principal_any,
)
from app.endpoints.request_context import (
    resolve_request_tool_context_admin as _resolve_request_tool_context_admin,
    set_resolved_request_tool_context as _set_resolved_request_tool_context,
)
from app.endpoints.shared import (
    AGENTFLOW_ERROR_CODE_HEADER,
    CALL_ID_MAX_LENGTH,
    CALL_ID_PATTERN,
    CONVERSATION_ACCESS_MANAGED_GRANT_SOURCES,
    CONVERSATION_ACCESS_SHARE_GRANT_SOURCE,
    CONVERSATION_ACCESS_VISIBILITY_GRANT_SOURCE,
    ERROR_CODE_ALREADY_PROCESSED,
    ERROR_CODE_DUPLICATE_IN_FLIGHT,
    ERROR_CODE_READ_ONLY_CONVERSATION,
    ERROR_CODE_ROOT_TURN_BUSY,
    ERROR_CODE_TURN_IN_FLIGHT,
    BaseAgentRequest,
    ChatResponseVariant,
    ConversationAccessPolicy,
    ConversationAccessShare,
    _agent_text_response_payload,
    _existing_chat_response_payload,
    _existing_chat_stream_event,
    _persist_error_assistant_message,
    _presented_artifacts_payload,
    _public_agent_text_response_payload,
    _resolve_agent_db_id,
    _workflow_run_record_payload,
    _workflow_updated_context_from_events,
    conflict_error,
    conversation_access_policy_to_grants,
    get_agent_by_id,
    logger,
    require_conversation_agent_scope,
)
from app.endpoints.sse_event_shapes import stream_accepted_event, stream_progress_event, stream_run_started_event
from app.middleware.auth0_middleware import (
    AuthenticatedPrincipal,
    get_current_principal,
    security,
)
from app.middleware.tracing_middleware import REQUEST_RECEIVED_AT_SCOPE_KEY
from config import settings as config_settings
from framework.agents.agent_factory import AgentFactory
from framework.agents.conversation_memory import (
    HistoryBudgetExceeded,
)
from framework.agents.registry_errors import AgentRegistryUnavailable
from framework.bootstrap.tenant_bootstrap import TenantBootstrapDeferred
from framework.budget import BudgetContext
from framework.cancellation import (
    OperationCancelled,
    await_with_cancellation,
    cancel_call,
    cancelled_outcome,
    deregister_call,
    is_call_active,
    register_call,
)
from framework.context.tool_context import (
    EVALUATION_SERVICE_IDENTITY,
    ensure_request_cache,
    get_auth_principal,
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
    EXPERIMENT_ORIGIN_TYPE,
    ConversationData,
    compare_variant_group,
    conversation_access_satisfies,
)
from framework.evals.context import eval_environment_scope, eval_environment_tool_catalog_scope
from framework.evals.reference import eval_environment_now
from framework.exceptions import FrameworkError
from framework.execution.request_preparation import (
    _extract_personalization,
    _load_prompt_configs,
    _load_user_settings,
)
from framework.execution.runtime_context import AgentInvocationMode, RuntimeContext
from framework.execution.scoped_runtime import (
    apply_runtime_effective_resources_to_request,
    constrain_runtime_memory_policy,
    executable_is_enabled_by_runtime_decisions,
    has_runtime_scope_context,
    merge_runtime_effective_settings,
    runtime_model_policy_overlay,
    runtime_resource_decisions,
)
from framework.guardrails.prompt_guardrails import prepare_prompt_guardrails
from framework.knowledge.retrieval_mode import resolve_retrieval_mode
from framework.llm.model_registry import agent_turn_reasoning, cheapest_supported_reasoning, get_model_spec
from framework.llm.utils import extract_provider
from framework.memory.sleep_time import schedule_memory_creation

# Third-party / framework imports
from framework.models.approval_models import ApprovalConfig
from framework.models.executable import Event, EventMetadata
from framework.models.memory_policy import resolve_memory_policy
from framework.observability.request_debug import request_debug_capture
from framework.observability.tracing import tag_span
from framework.prompts.block_registry import prompt_block_registry
from framework.prompts.db_blocks import (
    load_db_prompt_blocks,
    registered_prompt_block_overrides,
)
from framework.registry import tool_registry
from framework.security.redaction import error_payload_from_exception, redact_text, redact_value
from framework.services import agent_chat_runtime
from framework.services.access_control_service import require_conversation_access
from framework.services.agent_chat_error_classifier import (
    enrich_error_info,
)
from framework.services.agent_lab_conversations import is_agent_lab_candidate_conversation
from framework.services.budget_warning_service import (
    BudgetWarningPreflight,
    capture_preflight,
    project_completed_turn,
)
from framework.services.client_request_cancellation import (
    ClientRequestAdmission,
    admit_client_request_root,
    begin_client_request_execution,
    record_client_request_producer_drained,
)
from framework.services.conversation_root_turn_service import (
    RootTurnLease,
    bind_root_turn,
    check_current_root_turn,
    current_root_turn,
    detached_root_turn,
)
from framework.services.conversation_service import (
    COMPARE_VARIANT_ROOT_CALL_ID_SEPARATOR,
    ConversationService,
)
from framework.services.execution_contract import TERMINAL_OUTCOME_INCOMPLETE
from framework.services.failed_turn_retry import FailedTurnRetryRefused, accept_chat_turn, check_failed_turn_retry
from framework.services.goal_turn_review import review_goal_after_run_best_effort
from framework.services.prompt_config_service import PromptConfigReadTimeout
from framework.services.tenant_llm_service import resolve_tenant_model
from framework.services.tool_pre_authorization import effective_pre_authorized_tools
from framework.streaming.artifact_parsers import prime_tenant_artifact_types_best_effort
from framework.utils.async_tasks import fire_and_forget
from framework.utils.conversation_serializer import RootTurnBusy, hold_root_turn
from framework.utils.datetime_utils import as_utc_naive
from framework.utils.event_collection import collect_events_to_json

# Import execution utilities directly
from framework.utils.kwargs_utils import (
    build_call_id,
    build_capability_overrides,
    build_execution_kwargs,
    extract_client_continuation_ids,
)
from framework.utils.redis_pool import get_shared_redis, redis_key_segment
from framework.utils.request_dedup import (
    RequestLockLease,
    RequestLockUnavailable,
    get_request_lock_owner_token,
    try_acquire_request_lock,
)
from framework.utils.run_callback_registry import register_run_callback
from framework.utils.sse import (
    DEFAULT_SSE_CONNECTION_TIMEOUT,
    SseSlotLease,
    acquire_sse_slot_or_503,
    create_sse_response,
    try_acquire_sse_slot,
)

# Create router with authentication required for all routes
router = APIRouter(
    prefix="/agent",
    tags=["agent-execution"],
)

_ROOT_TURN_WAIT_STATUS_PHASE = "conversation_follow_up_wait"
_ROOT_TURN_WAIT_STATUS = "Waiting for a background update on this conversation to finish..."
_ROOT_TURN_BUSY_RETRY_AFTER_SECONDS = 30
# Spelled out rather than taken from ``fastapi.status``: ``status`` is already a
# local name in several nested helpers here, and shadowing it would read as a
# bug at every one of them.
CHAT_ACCEPTED_STATUS_CODE = 202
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
            "auth_admin_resolution", _resolve_request_tool_context_admin(current_user), timings_ms
        ),
    )
    if not executable_is_enabled_by_runtime_decisions(
        runtime_resource_decisions(current_user), executable=agent, resource_name=agent.name
    ):
        raise HTTPException(status_code=404, detail=f"Agent with ID '{agent_id}' not found")
    return agent, is_tenant_admin


async def _init_authenticated_request(
    *,
    current_user: AuthenticatedPrincipal,
    credentials: HTTPAuthorizationCredentials | None,
    agent_id: str,
    timings_ms: dict[str, float] | None = None,
) -> tuple[dict[str, Any], Any]:
    """Bind request context and load settings required by a real chat turn."""
    _bind_authenticated_request_context(current_user, credentials)
    user_settings, (agent, is_tenant_admin) = await asyncio.gather(
        _timed_request_dependency("auth_user_settings", _load_user_settings(current_user.user_id), timings_ms),
        _load_authenticated_agent(current_user, agent_id, timings_ms),
    )
    set_is_tenant_admin(is_tenant_admin)
    return user_settings, await agent.with_runtime_tool_catalog()


def _apply_agent_defaults(
    request: Any,
    user_settings: dict[str, Any],
    agent: Any,
) -> None:
    """Apply the executing agent's defaults, bounded by user privacy settings."""
    request.retrieval_mode = resolve_retrieval_mode(agent.config.retrieval_mode, request.retrieval_mode)
    request.memory_policy = constrain_runtime_memory_policy(
        resolve_memory_policy(
            request.memory_policy,
            agent.config.memory_policy,
            memory_enabled=user_settings["capabilities"]["memoryEnabled"],
        ),
        get_auth_principal(),
    )


def _build_runtime_kwargs(
    request: Any,
    *,
    user_id: str,
    show_reasoning: bool | None = None,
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
    if show_reasoning is not None:
        kwargs["show_reasoning"] = show_reasoning

    if include_capability_overrides:
        kwargs.update(build_capability_overrides(request))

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
        origin_metadata = dict(origin_metadata or {})
        if default_surface and "surface" not in origin_metadata:
            origin_metadata["surface"] = default_surface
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
    async def bind_runtime_artifact_types(self, request_context: RuntimeContext) -> frozenset[str]: ...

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
    if request_context is None:
        request_context = RuntimeContext()
    request_context.retrieval_mode = request.retrieval_mode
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
    # Trusted workflow execution is a service credential: a plain machine principal, or one that signs a run on
    # behalf of the workflow's owner (the API's run-as-owner token). A person's own token cannot set policies.
    if current_user.principal_type != "machine" and current_user.delegated_actor is None:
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


def _bind_tool_pre_authorizations(request: BaseAgentRequest, current_user: AuthenticatedPrincipal) -> list[str] | None:
    """Resolve the automation owner's tool grants that hold for this run (see tool_pre_authorization)."""
    grants = request.tool_pre_authorizations
    if grants is None:
        return None
    if current_user.principal_type != "machine" and current_user.delegated_actor is None:
        raise HTTPException(
            status_code=403,
            detail="tool_pre_authorizations can only be set by trusted workflow execution.",
        )
    declared: dict[str, ApprovalConfig | None] = {}
    for grant in grants:
        tool = tool_registry.get_tool(grant.tool_name)
        declared[grant.tool_name] = getattr(tool, "approval_config", None) if tool is not None else None
    return effective_pre_authorized_tools(grants, principal=current_user, declared_approvals=declared)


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
                _generate_title_background(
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
    """Allow switching for interactive user/embedded chats and legacy rows.

    Older user-chat conversations predate ``origin_type`` and therefore have
    ``None`` here. Explicit non-user origins remain pinned to their stored
    agent through the normal scope check.
    """
    origin_type = getattr(conversation, "origin_type", None)
    return allow_root_agent_switch and origin_type in (None, "user_chat", "embedded_chat")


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
        from app.endpoints.agent_lab import _require_writable_agent_lab_conversation

        await _require_writable_agent_lab_conversation(conversation)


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
        raise HTTPException(status_code=400, detail="Agent Lab conversations must be created through Agent Lab")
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
            raise HTTPException(
                status_code=404,
                detail=f"Conversation {requested_conversation_id} not found.",
            )
        if not _conversation_allows_root_agent_switch(
            existing,
            allow_root_agent_switch=allow_root_agent_switch,
        ):
            require_conversation_agent_scope(existing, agent_id)
        if getattr(existing, "origin_type", None) == EXPERIMENT_ORIGIN_TYPE and (
            experiment_id is None or existing.origin_id != experiment_id
        ):
            raise conflict_error(
                error_code=ERROR_CODE_READ_ONLY_CONVERSATION,
                message=f"Conversation {requested_conversation_id} is read-only.",
                extra={"conversation_id": requested_conversation_id},
            )
        requested_agent_lab_origin = origin_type == AGENT_LAB_ORIGIN_TYPE
        existing_agent_lab_origin = getattr(existing, "origin_type", None) == AGENT_LAB_ORIGIN_TYPE
        if (requested_agent_lab_origin or existing_agent_lab_origin) and not is_agent_lab_candidate_conversation(
            existing
        ):
            raise HTTPException(
                status_code=400,
                detail=f"Conversation {requested_conversation_id} is not an Agent Lab candidate conversation.",
            )
        if is_agent_lab_candidate_conversation(existing):
            from app.endpoints.agent_lab import _require_writable_agent_lab_conversation

            await _require_writable_agent_lab_conversation(existing)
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
    budget_warning_preflight: BudgetWarningPreflight | None = None,
    tenant_id: str | None = None,
    user_id: str | None = None,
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
    sse_lease: SseSlotLease | None,
) -> Any:
    try:
        # The turn already ran; free the dedup slot now so a fast-follow retry
        # replays the persisted turn instead of waiting out the TTL.
        if lock_lease is not None:
            await lock_lease.release()
        if stream:
            return create_sse_response(
                _existing_chat_stream_events(existing_response),
                cancel_on_disconnect=False,
                sse_lease=sse_lease,
            )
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
) -> Any:
    """Move the lifecycle's exact SSE lease into a persisted-turn replay response."""
    return await _existing_chat_turn_response(
        existing_response=existing_response,
        stream=stream,
        lock_lease=lifecycle.lock_lease,
        sse_lease=lifecycle.take_sse_lease(),
    )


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
        except Exception as exc:  # noqa: BLE001 — cleanup must never mask the turn outcome
            logger.warning(f"Failed to release conversation-turn lock for {lease.conversation_id}: {exc}")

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
        state.prepared_active_goal = await _prepare_active_goal_review_target(
            conversation,
            conversation_id=conversation.id,
            surface=surface,
        )
    request_context = RuntimeContext(
        goal_mode_active=state.prepared_active_goal.snapshot is not None,
        artifacts=request.artifacts,
    )
    await tool_catalog.bind_runtime_artifact_types(request_context)
    state.approval_policy_context = _resolve_and_validate_tools(
        tool_catalog,
        request,
        current_user,
        request_context=request_context,
    )


def _tool_preflight_before_conversation_create(
    *,
    state: _ToolPreflightState,
    tool_catalog: _ToolCatalogResolver,
    request: BaseAgentRequest,
    current_user: AuthenticatedPrincipal,
    surface: str,
) -> Callable[[], Awaitable[None]] | None:
    if not _request_needs_tool_validation(request):
        return None

    async def prepare() -> None:
        await _prepare_tool_preflight(
            None,
            state=state,
            tool_catalog=tool_catalog,
            request=request,
            current_user=current_user,
            surface=surface,
        )

    return prepare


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
class _GoalReviewTarget:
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
    lock_requested = lock_conversation_id is not None and lock_message_id is not None

    # Both children register what they took on ``lifecycle`` *before* returning.
    # That is what makes the cancellation unwind below possible: if the gather
    # is cancelled after a child has completed its Redis round trip, the awaited
    # value never reaches this frame, so the lifecycle is the only remaining
    # handle on the acquisition.
    async def _acquire_lock() -> bool:
        if not lock_requested:
            return True
        acquired = await try_acquire_request_lock(
            tenant_id=current_user.tenant_name,
            conversation_id=lock_conversation_id,
            message_id=lock_message_id,
            ttl_sec=lock_ttl_sec,
        )
        if acquired:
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
        return acquired

    async def _acquire_slot() -> None:
        if not stream:
            return
        lifecycle.sse_lease = await acquire_sse_slot_or_503(
            tenant_id=current_user.tenant_name,
            user_id=current_user.user_id,
            acquire=try_acquire_sse_slot,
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
        raise HTTPException(status_code=409, detail=duplicate_detail)

    if isinstance(slot_outcome, BaseException):
        await lifecycle.release_lock_if_unhanded()
        raise slot_outcome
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
    agent_id: str | None,
    run_id: str | None,
    root_call_id: str,
    active_goal_id: str | None = None,
    active_goal_version: int | None = None,
    goal_review_target: _GoalReviewTarget | None = None,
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
    review_goal_id = goal_review_target.goal_id if goal_review_target is not None else active_goal_id
    review_goal_version = goal_review_target.goal_version if goal_review_target is not None else active_goal_version
    await review_goal_after_run_best_effort(
        conversation_id=conversation_id,
        root_call_id=root_call_id,
        status=final_status,
        goal_id=review_goal_id,
        expected_goal_version=review_goal_version,
        user_id=user_id,
        agent_id=agent_id,
    )
    return final_status, error_info


def _compare_variant_root_call_id(turn_root_call_id: str, variant_index: int) -> str:
    """Derive a per-variant cancellation handle from the turn's root call id.

    Variant 0 reuses the turn id so the ``conversation_runs`` row, the
    cancellation handle the client already received via ``run.started``, and
    ``derive_run_status_from_events`` all keep pointing at a real execution.
    Later variants need distinct ids because the runtime call registry rejects
    a second in-flight run under the same handle.
    """
    if variant_index == 0:
        return turn_root_call_id
    return f"{turn_root_call_id}{COMPARE_VARIANT_ROOT_CALL_ID_SEPARATOR}{variant_index}"


def _compare_group_id(turn_root_call_id: str) -> str:
    """The group key streamed live, identical to the one a reload rebuilds.

    ``TimelineService`` publishes ``compare_variant_group(root_call_id)`` on the
    rebuilt assistant message. Streaming any other key (a decorated id, say)
    would make one turn look like two different groups depending on whether the
    client watched it live or reloaded the conversation.
    """
    group_id = compare_variant_group(turn_root_call_id)
    if group_id is None:
        raise ValueError("turn_root_call_id must be a non-empty string")
    return group_id


def _variant_runtime_kwargs(
    base_kwargs: dict[str, Any], variant: ChatResponseVariant, *, agent_default_model: str
) -> dict[str, Any]:
    """Layer one variant's LLM overrides over the turn's own overrides.

    Only fields the variant actually set are applied, so an empty variant runs
    with the turn's settings (and then the agent default) rather than being
    forced onto some placeholder model or temperature.

    The turn's reasoning was chosen for the turn's model, so a variant that
    states its own reasoning or runs a different model does not carry it; a
    different-model variant with no reasoning of its own runs on the agent
    default. "Different" is measured against the model the turn actually runs:
    its own override, or the agent default when the request names none.
    """
    variant_kwargs = dict(base_kwargs)
    turn_model = base_kwargs.get("model", agent_default_model)
    if variant.reasoning is not None or (variant.model is not None and variant.model != turn_model):
        variant_kwargs.pop("reasoning", None)
        variant_kwargs.pop("reasoning_effort", None)
    if variant.model is not None:
        variant_kwargs["model"] = variant.model
    if variant.temperature is not None:
        variant_kwargs["temperature"] = variant.temperature
    if variant.reasoning is not None:
        variant_kwargs["reasoning"] = variant.reasoning
    return variant_kwargs


def _clone_runtime_context_for_variant(request_context: RuntimeContext) -> RuntimeContext:
    """Give a variant its own RuntimeContext.

    ``RuntimeContext`` is documented as per-run and is mutated during the run
    (the resolved model is pinned onto it, response preferences and timings are
    written). Concurrent variants sharing one instance would race, so each gets
    a deep copy of the prepared context rather than a reference to it.
    """
    return copy.deepcopy(request_context)


def _tag_compare_variant_event(
    event: Any,
    *,
    variant_index: int,
    compare_group_id: str,
    variant_root_call_id: str,
) -> Any:
    """Stamp variant identity where the client actually receives it.

    ``Agent.run`` yields ``Event`` dataclasses and ``event_to_base_dict`` is a
    field whitelist, so an extra attribute (or a key set on the event object)
    never reaches the wire. ``metadata.additional_data`` is the one channel the
    serializer splats through verbatim, and it lands the tags under
    ``metadata`` — the same place a reload publishes them from
    ``TimelineService`` — so the live and rebuilt contracts agree.
    """
    identity = {"compare_group_id": compare_group_id, "variant_index": variant_index}
    if isinstance(event, Event):
        # An event without metadata still has to be demultiplexable, so
        # synthesize the container rather than dropping the tags.
        event_metadata = event.metadata or EventMetadata()
        return replace(
            event,
            root_call_id=event.root_call_id or variant_root_call_id,
            metadata=replace(event_metadata, additional_data={**event_metadata.additional_data, **identity}),
        )
    if isinstance(event, dict):
        dict_metadata = event.get("metadata")
        return {
            **event,
            "root_call_id": event.get("root_call_id") or variant_root_call_id,
            "metadata": {**dict_metadata, **identity} if isinstance(dict_metadata, dict) else dict(identity),
        }
    return event


def _compare_variant_error_event(variant_root_call_id: str, exc: BaseException) -> dict[str, Any]:
    """Report a dead variant in the canonical root-error shape.

    ``is_root_error_event`` matches ``call_id == root_call_id`` and reads
    ``content.error_type``/``content.error_message``; a bespoke shape leaves
    variant 0 — the variant that owns the turn's ``conversation_runs`` row —
    finalizing as ``completed`` after it blew up. The exception text is
    redacted because this payload is client-visible.
    """
    error_info = enrich_error_info(
        {
            "error_type": redact_text(type(exc).__name__, max_chars=256),
            "error_message": redact_text(str(exc)),
            "root_call_id": variant_root_call_id,
        },
        exc=exc,
        request_id=variant_root_call_id,
    )
    return _detached_stream_error_payload(variant_root_call_id, error_info)


async def _merged_compare_variant_stream(
    *,
    variant_streams: list[tuple[int, str, AsyncIterator[Any]]],
    compare_group_id: str,
) -> AsyncIterator[Any]:
    """Interleave N compare variant runs into one tagged event stream.

    Presenting the fan-out as a single generator keeps every consumer below it
    (``consume_agent_chat_stream`` and its run/lock/watchdog/memory handling)
    unchanged — it still sees one stream for one turn.

    Each event is stamped with ``variant_index`` and ``compare_group_id`` so the
    client can demultiplex, and carries the variant's own ``root_call_id`` so
    persisted parts stay groupable per variant.

    Variants fail independently: a variant that raises yields a variant-scoped
    error event and the remaining variants keep streaming.
    """
    queue: asyncio.Queue[tuple[int, str, Any] | None] = asyncio.Queue()

    async def _pump(variant_index: int, variant_root_call_id: str, events: AsyncIterator[Any]) -> None:
        try:
            async with contextlib.aclosing(events) as guarded:
                async for event in guarded:
                    await queue.put((variant_index, variant_root_call_id, event))
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - one variant failing must not abort the others
            logger.error(
                "Compare variant run failed",
                data={
                    "compare_group_id": compare_group_id,
                    "variant_index": variant_index,
                    "root_call_id": variant_root_call_id,
                    "error": redact_text(str(exc)),
                },
                exc_info=True,
            )
            error_event = _compare_variant_error_event(variant_root_call_id, exc)
            await queue.put((variant_index, variant_root_call_id, error_event))
        finally:
            await queue.put(None)

    pumps = [
        asyncio.create_task(
            _pump(variant_index, variant_root_call_id, events),
            name=f"compare_variant_{compare_group_id}_{variant_index}",
        )
        for variant_index, variant_root_call_id, events in variant_streams
    ]

    remaining = len(pumps)
    try:
        while remaining > 0:
            item = await queue.get()
            if item is None:
                remaining -= 1
                continue
            variant_index, variant_root_call_id, event = item
            yield _tag_compare_variant_event(
                event,
                variant_index=variant_index,
                compare_group_id=compare_group_id,
                variant_root_call_id=variant_root_call_id,
            )
    finally:
        for pump in pumps:
            if not pump.done():
                pump.cancel()
        await asyncio.gather(*pumps, return_exceptions=True)


def _build_chat_variant_run(
    *,
    agent: Any,
    request: BaseAgentRequest,
    prepared_run: Any,
    conversation_id: str,
    message_id: str,
    persist_trace_phases: bool,
    request_started_at: float,
    guardrail_execution_plan: Any,
    conversation_run_id: str | None,
    variant_root_call_id: str,
    variant_initial_seq: int,
    variant_request_context: RuntimeContext,
    variant_kwargs: dict[str, Any],
    variant_cancellation_token: asyncio.Event | None = None,
) -> AsyncIterator[Any]:
    """Start one completion for a turn.

    The single-completion path and every compare variant go through here, so a
    variant differs from an ordinary answer only in its call id, seq slot,
    context, and LLM overrides — never in how it is run.

    Passing ``variant_cancellation_token`` hands the run a token somebody else
    owns, so it neither registers nor deregisters its own handle; leaving it
    ``None`` keeps the default self-registration.
    """
    return agent.run(
        input=prepared_run.agent_input,
        stream=True,
        verbose=request.verbose,
        call_id=variant_root_call_id,
        cancellation_token=variant_cancellation_token,
        conversation_id=conversation_id,
        message_id=message_id,
        conversation_history=prepared_run.conversation_history,
        request_context=variant_request_context,
        initial_seq=variant_initial_seq,
        user_turn_started_at=prepared_run.user_turn_started_at,
        persist_trace_phases=persist_trace_phases,
        request_started_at=request_started_at,
        history_preloaded=True,
        preloaded_last_response=prepared_run.preloaded_last_response,
        last_response_prechecked=True,
        allow_background_cold_start_summary=True,
        guardrail_execution_plan=guardrail_execution_plan,
        prompt_background_job_scheduled=True,
        guardrail_run_id=conversation_run_id,
        guardrail_user_prompt=request.message,
        **variant_kwargs,
    )


@dataclass(slots=True)
class _CompareVariantSlot:
    """One variant's pre-reserved execution resources."""

    variant_index: int
    root_call_id: str
    initial_seq: int
    request_context: RuntimeContext
    variant: ChatResponseVariant
    cancellation_handle: str
    cancellation_token: asyncio.Event
    started: bool = False
    registration_owned: bool = True

    async def release_registration(self) -> None:
        if not self.registration_owned:
            return
        self.registration_owned = False
        await deregister_call(self.cancellation_handle)

    async def release_unstarted_registration(self) -> None:
        if not self.started:
            await self.release_registration()


async def _allocate_compare_variant_slots(
    *,
    response_variants: list[ChatResponseVariant],
    turn_root_call_id: str,
    conversation_id: str,
    base_initial_seq: int,
    base_request_context: RuntimeContext,
    resources: contextlib.AsyncExitStack,
) -> list[_CompareVariantSlot]:
    """Reserve each variant's seq block, cancellation handle, and context.

    Allocated before the run starts because prompt guardrails need every
    variant's assistant seq up front — a verdict has to be able to reach all of
    them, not just the one that inherits the turn's identity.

    Variant 0 inherits the turn's seq slot and prepared context. Every response
    has its own cancellation handle, separate from the whole-turn handle.
    """
    slots: list[_CompareVariantSlot] = []
    for variant_index, variant in enumerate(response_variants):
        variant_root_call_id = _compare_variant_root_call_id(turn_root_call_id, variant_index)
        if variant_index == 0:
            variant_initial_seq = base_initial_seq
            variant_request_context = base_request_context
        else:
            await _ensure_runtime_call_id_available(variant_root_call_id)
            variant_initial_seq = await ConversationService.reserve_conversation_part_seq_block(conversation_id)
            variant_request_context = _clone_runtime_context_for_variant(base_request_context)
        # The public primary ID remains the whole-turn Stop handle.
        cancellation_handle = build_call_id("compare_response") if variant_index == 0 else variant_root_call_id
        response_token = await register_call(cancellation_handle, require_distributed=True)
        slots.append(
            _CompareVariantSlot(
                variant_index=variant_index,
                root_call_id=variant_root_call_id,
                initial_seq=variant_initial_seq,
                request_context=variant_request_context,
                variant=variant,
                cancellation_handle=cancellation_handle,
                cancellation_token=response_token,
            )
        )
        resources.push_async_callback(slots[-1].release_unstarted_registration)
    from framework.database.connection import get_async_session
    from framework.services.conversation_root_turn_service import RootTurnAuthorityLost, current_root_turn
    from framework.services.response_write_fences import register_response_roots_in_session

    lease = current_root_turn()
    if lease is None or lease.run_id is None:
        raise RootTurnAuthorityLost("Compare responses require their actual admitted root")
    async with get_async_session() as session, session.begin():
        await register_response_roots_in_session(
            session,
            lease.run_id,
            [slot.root_call_id for slot in slots],
            cancellation_handles={slot.root_call_id: slot.cancellation_handle for slot in slots},
        )
    lease.response_root_call_ids = tuple(slot.root_call_id for slot in slots)
    return slots


def _compare_variant_guardrail_targets(slots: list[_CompareVariantSlot]) -> tuple[tuple[str, int], ...]:
    """Variant targets beyond the first, for the prompt-guardrail job."""
    return tuple((slot.root_call_id, slot.initial_seq) for slot in slots[1:])


def _build_compare_variant_streams(
    *,
    slots: list[_CompareVariantSlot],
    base_kwargs: dict[str, Any],
    agent_default_model: str,
    build_run: Callable[..., AsyncIterator[Any]],
    turn_cancellation_token: asyncio.Event,
) -> list[tuple[int, str, AsyncIterator[Any]]]:
    """Start every variant over the shared prepared history.

    Each variant replays the SAME history and the SAME persisted user part, so
    they are true alternatives from one checkpoint rather than a sequence.

    Every response uses its pre-admitted private token. Whole-turn cancellation
    is mirrored to all of them; selecting a winner cancels only losing tokens.
    """
    return [
        (
            slot.variant_index,
            slot.root_call_id,
            _owned_compare_response_stream(
                slot,
                build_run(
                    variant_root_call_id=slot.root_call_id,
                    variant_initial_seq=slot.initial_seq,
                    variant_request_context=slot.request_context,
                    variant_kwargs=_variant_runtime_kwargs(
                        base_kwargs, slot.variant, agent_default_model=agent_default_model
                    ),
                    variant_cancellation_token=slot.cancellation_token,
                ),
            ),
        )
        for slot in slots
    ]


async def _owned_compare_response_stream(slot: _CompareVariantSlot, events: AsyncIterator[Any]) -> AsyncIterator[Any]:
    from framework.services.conversation_root_turn_service import current_root_turn

    lease = current_root_turn()
    if lease is None or slot.root_call_id not in lease.response_root_call_ids:
        raise RuntimeError("Compare response has no admitted owner")
    slot.started = True
    try:
        async with contextlib.aclosing(events) as producer:
            async for event in producer:
                outcome = agent_chat_runtime.root_end_terminal_status(event, slot.root_call_id)
                if agent_chat_runtime.is_root_error_event(event, slot.root_call_id):
                    error = agent_chat_runtime.error_info_from_event(event)
                    outcome = (
                        ("cancelled", None) if error.get("error_type") == "OperationCancelled" else ("failed", error)
                    )
                elif outcome is None:
                    error = agent_chat_runtime.root_end_error_info(
                        event, slot.root_call_id
                    ) or agent_chat_runtime.root_max_turns_truncation_info(event, slot.root_call_id)
                    if error is not None:
                        outcome = ("failed", error)
                    elif (
                        agent_chat_runtime.is_root_end_event(event, slot.root_call_id)
                        and slot.root_call_id not in lease.response_outcomes
                    ):
                        outcome = ("completed", None)
                if outcome is not None:
                    lease.response_outcomes[slot.root_call_id] = outcome
                yield event
    except Exception as exc:
        lease.response_outcomes[slot.root_call_id] = ("failed", error_payload_from_exception(exc))
        raise
    finally:
        await slot.release_registration()


async def _cancel_compare_variants_on_turn_cancel(
    *,
    turn_cancellation_token: asyncio.Event,
    sibling_root_call_ids: list[str],
) -> None:
    """Fan a cancel of the turn out to the variant handles nobody else knows.

    A turn has exactly one ``conversation_runs`` row and its ``root_call_id`` is
    variant 0's handle, so /cancel/run and regenerate's preflight
    (``cancel_active_runs_for_conversation``) can only ever flip that one token.
    Without this mirror, variants 1..N keep running tools, burning tokens, and
    writing parts after the turn they belong to was stopped or replaced.

    Cancelling here is the internal cascade of an already-authorized turn
    cancel, so it uses the registry's admin wildcard the way the SSE-disconnect
    path does rather than re-resolving an owner.
    """
    await turn_cancellation_token.wait()
    for sibling_root_call_id in sibling_root_call_ids:
        try:
            await cancel_call(sibling_root_call_id)
        except Exception as exc:  # noqa: BLE001 - one sibling failing must not strand the others
            logger.warning(
                "Failed to cancel compare variant alongside its turn",
                data={"root_call_id": sibling_root_call_id, "error": redact_text(str(exc))},
            )


async def _compare_variant_fan_out(
    *,
    slots: list[_CompareVariantSlot],
    turn_root_call_id: str,
    base_kwargs: dict[str, Any],
    agent_default_model: str,
    build_run: Callable[..., AsyncIterator[Any]],
    turn_cancellation_token: asyncio.Event,
) -> AsyncIterator[Any]:
    """Run the compare fan-out under the turn's single cancellation handle.

    The turn registers that handle before it waits for root-turn ownership and
    keeps it until the turn settles, so a stop that lands after variant 0
    already finished still finds something to cancel. The mirror stops every
    response without making the primary response token the whole-turn token.
    """
    cancel_mirror = asyncio.create_task(
        _cancel_compare_variants_on_turn_cancel(
            turn_cancellation_token=turn_cancellation_token,
            sibling_root_call_ids=[slot.cancellation_handle for slot in slots],
        ),
        name=f"compare_variant_cancel_mirror_{turn_root_call_id}",
    )
    try:
        merged = _merged_compare_variant_stream(
            variant_streams=_build_compare_variant_streams(
                slots=slots,
                base_kwargs=base_kwargs,
                agent_default_model=agent_default_model,
                build_run=build_run,
                turn_cancellation_token=turn_cancellation_token,
            ),
            compare_group_id=_compare_group_id(turn_root_call_id),
        )
        async with contextlib.aclosing(merged) as guarded:
            async for event in guarded:
                yield event
        from framework.services.conversation_root_turn_service import current_root_turn

        lease = current_root_turn()
        if lease is not None:
            lease.response_stream_finished = True
    finally:
        cancel_mirror.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await cancel_mirror


def _build_turn_event_generator(
    *,
    slots: list[_CompareVariantSlot] | None,
    turn_root_call_id: str,
    base_initial_seq: int,
    base_request_context: RuntimeContext,
    base_kwargs: dict[str, Any],
    agent_default_model: str,
    build_run: Callable[..., AsyncIterator[Any]],
    turn_cancellation_token: asyncio.Event,
) -> AsyncIterator[Any]:
    """Build the turn's event stream: one completion, or a merged compare fan-out."""
    if slots is None:
        return build_run(
            variant_root_call_id=turn_root_call_id,
            variant_initial_seq=base_initial_seq,
            variant_request_context=base_request_context,
            variant_kwargs=base_kwargs,
            variant_cancellation_token=turn_cancellation_token,
        )
    return _compare_variant_fan_out(
        slots=slots,
        turn_root_call_id=turn_root_call_id,
        base_kwargs=base_kwargs,
        agent_default_model=agent_default_model,
        build_run=build_run,
        turn_cancellation_token=turn_cancellation_token,
    )


def _reject_response_variants_without_stream(request: BaseAgentRequest) -> None:
    """Compare variants require SSE.

    The non-stream response shape carries exactly one assistant answer, so there
    is nowhere to put variants 2..N. Reject rather than silently running (and
    billing) every variant and returning one.
    """
    if request.response_variants is not None and not request.stream:
        raise HTTPException(status_code=422, detail="response_variants requires stream=true.")


async def _serialized_chat_run(
    *,
    conversation_id: str,
    event_generator: AsyncIterator[Any],
    turn_lease: RootTurnLease,
    request_context: RuntimeContext | None = None,
    goal_review_target: _GoalReviewTarget | None = None,
) -> AsyncIterator[Any]:
    """Consume a /chat run under the root-turn lease its turn already holds.

    Binding here makes the consuming task the lease owner, so authority loss
    cancels the task actually running the agent. Every event is checked against
    the lease before it is delivered.
    """
    with bind_root_turn(turn_lease):
        async with contextlib.aclosing(event_generator) as guarded:
            if request_context is not None and request_context.goal_mode_active:
                snapshot = await refresh_goal_mode_for_turn(
                    request_context,
                    conversation_id=conversation_id,
                )
                if goal_review_target is not None:
                    goal_review_target.goal_id = snapshot.goal.id if snapshot is not None else None
                    goal_review_target.goal_version = snapshot.goal.version if snapshot is not None else None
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
            raise HTTPException(status_code=503, detail="Durable cancellation activity visibility is unavailable.")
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
            raise HTTPException(status_code=404, detail="Conversation was not found in the selected scope.") from exc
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
            raise HTTPException(status_code=503, detail="Durable cancellation activity registration is unavailable.")
        raise OperationCancelled(root_call_id, cancellation_token=token)
    return token, admission


async def _reload_chat_conversation_for_turn(
    conversation_id: str,
    *,
    current_user: AuthenticatedPrincipal,
    agent_id: str,
) -> ConversationData:
    """Read mutable history checkpoints only after acquiring root-turn ownership."""
    conversation = await ConversationService.get_conversation(conversation_id, user_id=current_user.user_id)
    if conversation is None or not conversation_access_satisfies(conversation.access_level, "editor"):
        raise HTTPException(status_code=404, detail=f"Conversation {conversation_id} not found.")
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
        started_at = as_utc_naive(eval_environment_now(eval_environment))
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
        raise HTTPException(
            status_code=503,
            detail=f"{ERROR_CODE_ROOT_TURN_BUSY}: Another turn on this conversation is still running. Retry shortly.",
            headers={
                "Retry-After": str(_ROOT_TURN_BUSY_RETRY_AFTER_SECONDS),
                AGENTFLOW_ERROR_CODE_HEADER: ERROR_CODE_ROOT_TURN_BUSY,
            },
        ) from exc
    resources.enter_context(bind_root_turn(turn_lease))
    if client_admission is not None:
        await begin_client_request_execution(client_admission)
    turn_conversation = (
        conversation
        if is_new_conversation
        else await _reload_chat_conversation_for_turn(conversation.id, current_user=current_user, agent_id=agent_db_id)
    )
    return await prepare(turn_conversation, admitted_input), turn_lease, turn_token


async def _resolve_chat_conversation(
    *,
    requested_conversation_id: str | None,
    current_user: Any,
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
    Extracted from ``_chat_with_agent_impl`` because that function sits at the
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
        experiment_id=experiment_id,
    )
    return resolve_result, False


def _conversation_owner_for_turn(
    request: BaseAgentRequest,
    *,
    current_user: AuthenticatedPrincipal,
    experiment_id: str | None,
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
            "visibility": "tenant",
            "shares": [*policy.shares, ConversationAccessShare(user_id=current_user.user_id, access_level="editor")],
        }
    )
    return EVALUATION_SERVICE_IDENTITY.user_id


def _require_experiment_conversation_origin(
    conversation: ConversationData,
    *,
    experiment_id: str | None,
) -> None:
    if experiment_id is None or conversation.origin_type == EXPERIMENT_ORIGIN_TYPE:
        return
    raise HTTPException(
        status_code=409,
        detail="Internal experiment turns require an experiment-owned conversation.",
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
    _apply_agent_defaults(request, user_settings, agent)
    set_personalization(_extract_personalization(user_settings))
    set_memory_policy(request.memory_policy.model_dump() if request.memory_policy else None)
    set_agent_id(agent._db_agent_id)
    set_agent_name(agent.name)

    if request.skills is not None:
        set_skills(request.skills)
    if request.artifacts is not None:
        set_artifacts(request.artifacts)
    return _resolve_agent_db_id(agent, request_agent_id)


def _isolate_evaluation_settings(
    request: BaseAgentRequest,
    user_settings: dict[str, Any],
    *,
    is_evaluation: bool,
) -> dict[str, Any]:
    """Exclude the initiator's private context before evaluation prompt preparation."""
    if not is_evaluation:
        return user_settings
    request.session_context = None
    return {
        **user_settings,
        "personalization": None,
        "capabilities": {**user_settings["capabilities"], "memoryEnabled": False},
    }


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
    goal_review_target: _GoalReviewTarget | None = None,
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
            agent_id=agent_id,
            run_id=run_id,
            root_call_id=root_call_id,
            active_goal_id=active_goal_id,
            active_goal_version=active_goal_version,
            goal_review_target=goal_review_target,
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
                except Exception as release_exc:  # noqa: BLE001 — cleanup must not mask the run outcome
                    logger.warning(
                        f"Failed to release request lock for non-stream chat {conversation_id}: {release_exc}"
                    )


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
    build_in_progress_response: Callable[[], Awaitable[dict[str, Any]]] | None = None,
    build_accepted_response: Callable[[], Awaitable[Any]] | None = None,
    include_trace_phases: bool = False,
    active_goal_id: str | None = None,
    active_goal_version: int | None = None,
    goal_review_target: _GoalReviewTarget | None = None,
    cancel_on_request_cancel: Callable[[], Awaitable[None]] | None = None,
) -> Any:
    """Run an already-prepared agent generator to a terminal HTTP response.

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
                active_goal_target=goal_review_target,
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
            goal_review_target=goal_review_target,
            execution_resources=lifecycle.execution_resources,
            lock_lease=lifecycle.lock_lease,
            persist_error_on_failure=persist_error_on_failure,
            cancelled_message=cancelled_message,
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
            return await build_accepted_response()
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


# =============================================================================
# AGENT EXECUTION
# =============================================================================


@router.post("/{id}/chat")
async def chat_with_agent(
    request: BaseAgentRequest,
    http_request: StarletteRequest = None,  # type: ignore[assignment]
    id: str = Path(..., description="The agent ID"),
    current_user: AuthenticatedPrincipal = Security(
        get_current_principal,
        scopes=[MACHINE_AGENT_CHAT_SCOPE],
    ),
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
) -> Any:
    """Execute an agent with the given message (tenant-scoped, user or machine auth)."""
    current_user = await get_execution_principal(http_request, current_user)
    return await _chat_with_agent_impl(
        request=request,
        id=id,
        current_user=current_user,
        credentials=credentials,
        http_request=http_request,
        allow_root_agent_switch=True,
        request_started_at=(
            http_request.scope.get(REQUEST_RECEIVED_AT_SCOPE_KEY) if http_request is not None else None
        ),
    )


# Smallest output budget the OpenAI Responses API accepts (``max_output_tokens``
# floor). max_tokens=0 — the Anthropic prefill knob — is rejected by OpenAI, but
# the automatic prefix cache is written regardless of output size, so the warm
# request only needs the minimum valid budget. The request returns ``incomplete``
# (no useful output); we never read it.
_OPENAI_PREWARM_MAX_OUTPUT_TOKENS = 16
# A warm's prefix stays cached for at least the shortest lifetime either
# supported provider offers (Anthropic's 5m TTL, OpenAI's 5-10 min in-memory
# retention), so a repeat warm inside 90% of that window only bills the prefix
# again. Every provider hit also refreshes that lifetime.
_PREWARM_CLAIM_SECONDS = 270
# Limit speculative backend preparation independently of real chat admission.
_PREWARM_PREPARATION_LIMIT = 2
_prewarm_preparation_gates: WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore] = WeakKeyDictionary()


async def _build_prewarm_request_context(
    *,
    user_id: str,
    agent_name: str,
    owner_agent_id: str | None,
    budget_context: BudgetContext | None,
) -> RuntimeContext:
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
    # The warm issues a real provider attempt, so it needs the same trusted
    # budget context the turn it is warming for would carry. Without it the
    # attempt is refused for lack of one and the cache is never warmed.
    request_context = RuntimeContext(
        agent_invocation_mode=AgentInvocationMode.DIRECT,
        budget_context=budget_context,
    )
    prompt_configs = await _load_prompt_configs(user_id)
    if prompt_configs:
        request_context.prompt_configs = prompt_configs
    db_prompt_blocks = await load_db_prompt_blocks(
        agent_name,
        owner_agent_id=owner_agent_id,
        include_disabled=True,
        include_all_dynamic_overrides=False,
    )
    request_context.set_db_prompt_block_rows(db_prompt_blocks)
    prompt_block_overrides = registered_prompt_block_overrides(db_prompt_blocks)
    if prompt_block_overrides:
        request_context.set_prompt_block_overrides(prompt_block_overrides)
    return request_context


@router.post("/{id}/prewarm", status_code=202)
async def prewarm_agent_cache(
    http_request: StarletteRequest = None,  # type: ignore[assignment]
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

    The SPA warms once per agent and conversation, so a new chat warms twice and
    every opened conversation warms again. With Redis configured, a warm first
    claims its exact prefix (tenant, agent, model, messages, tools) for
    ``_PREWARM_CLAIM_SECONDS``; a warm that finds the claim held returns
    ``{"status": "warm"}`` without a provider call. Without Redis every warm is
    sent.
    """
    require_user_or_scoped_machine_principal_any(
        current_user,
        required_scopes=(MACHINE_AGENT_CHAT_SCOPE,),
        detail="Machine token is missing required scope for agent chat execution.",
    )
    loop = asyncio.get_running_loop()
    gate = _prewarm_preparation_gates.setdefault(loop, asyncio.Semaphore(_PREWARM_PREPARATION_LIMIT))
    async with gate:
        return await _prewarm_agent_cache_impl(
            http_request=http_request, id=id, current_user=current_user, credentials=credentials
        )


async def _prewarm_agent_cache_impl(
    *,
    http_request: StarletteRequest | None,
    id: str,
    current_user: AuthenticatedPrincipal,
    credentials: HTTPAuthorizationCredentials | None,
) -> dict[str, Any]:
    current_user = await get_execution_principal(http_request, current_user)
    _bind_authenticated_request_context(current_user, credentials)
    agent, is_tenant_admin = await _load_authenticated_agent(current_user, id)
    set_is_tenant_admin(is_tenant_admin)
    agent._ensure_initialized()
    if agent._db_agent_id:
        set_agent_id(agent._db_agent_id)
    set_agent_name(agent.name)

    # Warm the configured agent model used by the first turn.
    requested_model = agent.config.llm_config["model"]
    tenant_id = get_tenant_id()
    resolved = await resolve_tenant_model(tenant_id, requested_model, allow_fallback=True)
    target_model = resolved.model
    provider = extract_provider(target_model, default=None)
    if provider not in {"anthropic", "openai"}:
        # Fail loud — no silent fallback. A provider we haven't validated a warm
        # parameterization for would either error opaquely or warm nothing.
        raise HTTPException(
            status_code=400,
            detail=f"Prompt-cache pre-warming is not supported for provider '{provider}' (model '{target_model}').",
        )

    request_context = await _build_prewarm_request_context(
        user_id=current_user.user_id,
        agent_name=agent.name,
        owner_agent_id=agent._db_agent_id,
        budget_context=current_user.runtime_budget_context,
    )
    await agent.bind_runtime_artifact_types(request_context)
    system_messages = agent._build_system_messages(request_context=request_context)
    tools = agent._resolve_selected_tool_definitions(None, request_context=request_context)
    # The single user message sits after the cache breakpoint; its content is
    # irrelevant to the warmed prefix. Any non-whitespace placeholder works.
    warm_messages = [*system_messages, {"role": "user", "content": "."}]
    temperature = agent.config.llm_config["temperature"]
    target_spec = get_model_spec(target_model)
    if provider == "anthropic" and target_spec is not None and target_spec.thinking_mechanism == "adaptive":
        # Adaptive-thinking models key the tools+system cache on the thinking
        # effort, so a warm at any other effort writes a cache the real turn
        # never reads. Warm with the reasoning the agent's turn will send: its
        # configured intent, else the effective model's catalog default. A
        # per-message composer override still misses this warm.
        warm_reasoning = agent_turn_reasoning(agent.config.llm_config, target_model)
    else:
        # Anthropic budget-thinking models keep the tools+system cache across
        # thinking changes but reject thinking with ``max_tokens=0``, so they
        # warm without it. OpenAI warms with the cheapest intent too.
        warm_reasoning = cheapest_supported_reasoning(target_spec)

    redis_client = await get_shared_redis()
    if redis_client is not None:
        prefix = json.dumps(
            [
                agent.name,
                target_model,
                warm_reasoning.model_dump(mode="json") if warm_reasoning is not None else None,
                warm_messages,
                tools,
            ],
            separators=(",", ":"),
        )
        digest = hashlib.blake2b(prefix.encode("utf-8"), digest_size=16).hexdigest()
        claimed = await redis_client.set(
            f"agentflow_prompt_cache_prewarm:{redis_key_segment(tenant_id)}:{digest}",
            "1",
            nx=True,
            ex=_PREWARM_CLAIM_SECONDS,
        )
        if not claimed:
            logger.info(
                f"Prompt-cache pre-warm skipped for {agent.name}: prefix already warm",
                event="prompt_cache_prewarm.skipped_warm",
                data={"agent": agent.name, "model": target_model},
            )
            return {"status": "warm", "model": target_model}

    if provider == "anthropic":
        # max_tokens=0 prefills and writes the system+tools cache, returning
        # empty content. Anthropic's cache is content-addressed; the reasoning
        # intent was chosen above to match the cache the real turn reads.
        warm_coro = agent.llm_service.create_chat_completion(
            messages=warm_messages,
            model=target_model,
            temperature=temperature,
            stream=False,
            tools=tools,
            tool_choice="auto",
            max_tokens=0,
            reasoning=warm_reasoning,
            tenant_id=tenant_id,
            context=request_context,
            _resolved_model=resolved,
        )
    else:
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
            # The cheapest intent the model accepts, never a provider default.
            # A 16-token output cap has no room for hidden reasoning.
            reasoning=warm_reasoning,
            tenant_id=tenant_id,
            context=request_context,
        )

    # Background the prefill (bounded by the LLM service's request timeout) and
    # return immediately — the warm must never hold the HTTP request open for
    # the cold prefill it exists to hide. ``fire_and_forget`` keeps a strong task
    # reference and logs any failure.
    fire_and_forget(warm_coro, description=f"prompt_cache_prewarm:{agent.name}:{target_model}")
    return {"status": "scheduled", "model": target_model}


async def _register_completion_callback(request: BaseAgentRequest, run_id: str | None) -> bool:
    """Record where this turn's terminal outcome should be delivered.

    Registered against the run id, and only once the run row exists, so the
    record cannot outlive a turn that never started. Registration precedes
    execution because a run can finish — and try to deliver — before the caller
    regains control.

    Returns whether a callback was requested, which is what decides between
    the 202 and the blocking response. A requested callback that cannot be
    registered fails the turn with 503 instead of degrading to a blocking
    response: a missing run id (run tracking is down, so there is nothing to
    register against) or a registry write that failed means the delivery the
    caller relies on does not exist, and it must hear that now rather than
    wait out its own deadline.

    Extracted from ``_chat_with_agent_impl`` rather than inlined: that function
    already sits at the analyser's complexity ceiling, and three more branches
    tipped it over. Keeping this out of it also keeps the callback feature
    reviewable as one unit.
    """
    if request.callback_url is None or request.callback_secret is None:
        return False
    if not run_id:
        raise HTTPException(
            status_code=503,
            detail="Completion callback unavailable: the run could not be recorded; retry the request",
        )
    if not await register_run_callback(run_id, url=request.callback_url, secret=request.callback_secret):
        raise HTTPException(
            status_code=503,
            detail="Completion callback unavailable: the callback could not be registered; retry the request",
        )
    return True


def _accepted_chat_response_builder(
    *,
    registered: bool,
    conversation_id: str,
    run_id: str | None,
) -> Callable[[], Awaitable[JSONResponse]] | None:
    """Build the 202 responder for a turn whose callback is registered.

    Returns ``None`` when no callback will be delivered, which is how the
    caller stays on the blocking path — the two are the same decision, so they
    live in one place rather than as a conditional at the call site.

    A module-level factory rather than a closure inside
    ``_chat_with_agent_impl``: that function is already at the type analyser's
    complexity ceiling, and a nested definition plus its guard pushed it over.
    """
    if not registered:
        return None

    async def _build() -> JSONResponse:
        # Supplying a callback IS the caller stating it will not wait, so
        # holding the request open anyway forces it to abandon a live one — and
        # an abandoned request is indistinguishable from a failure at the
        # client, which is what produces timeout → retry → 409
        # duplicate_in_flight → orphaned run. It also stops pinning a
        # connection open for the length of an agent run, which matters at
        # tenant scale.
        return JSONResponse(
            status_code=CHAT_ACCEPTED_STATUS_CODE,
            content={
                "conversation_id": conversation_id,
                "run_id": run_id,
                "run_status": "running",
            },
        )

    return _build


def _chat_experiment_origin_override(
    experiment_id: str | None, eval_environment: str | None
) -> tuple[str, str, dict[str, Any]] | None:
    if experiment_id is None:
        return None
    metadata: dict[str, Any] = {"surface": "internal_eval"}
    if eval_environment is not None:
        metadata["eval_environment"] = eval_environment
    return EXPERIMENT_ORIGIN_TYPE, experiment_id, metadata


async def _completed_retry_response(
    *,
    accepted_run: Any,
    request: BaseAgentRequest,
    current_user: AuthenticatedPrincipal,
    lifecycle: _ExecutionLifecycle,
    conversation_id: str,
    message_id: str,
    chat_setup_tasks: list[asyncio.Task[Any]],
) -> Any:
    if accepted_run.status != "completed":
        return None
    await authorize_retry_resources(request, current_user=current_user, agent_id=accepted_run.metadata["agent_id"])
    existing_response = await _existing_chat_response_payload(
        conversation_id,
        message_id,
        user_id=current_user.user_id,
    )
    if existing_response is None:
        raise failed_turn_retry_http_error(
            FailedTurnRetryRefused(
                "completed_result_unavailable", run_id=accepted_run.id, root_call_id=accepted_run.root_call_id
            ),
            conversation_id=conversation_id,
            message_id=message_id,
        )
    await _cancel_and_drain_tasks(chat_setup_tasks)
    response = await _existing_chat_turn_lifecycle_response(
        lifecycle=lifecycle,
        existing_response=existing_response,
        stream=request.stream,
    )
    lifecycle.hand_off()
    return response


async def _replay_or_serialize_chat_turn(
    *,
    request: BaseAgentRequest,
    current_user: AuthenticatedPrincipal,
    lifecycle: _ExecutionLifecycle,
    conversation_id: str,
    message_id: str,
    is_new_conversation: bool,
    root_agent_switch_requested: bool,
    origin_id: str | None,
    request_lock_ttl_sec: int,
    chat_setup_tasks: list[asyncio.Task[Any]],
    accepted_request: dict[str, Any],
    stamp_preflight: Callable[[str, float], None],
) -> Any:
    """Return an existing response, or serialize and validate the new/retried turn before execution."""
    # A just-created conversation cannot already hold this turn's part, so
    # skip the two guaranteed-miss dedup queries (get_conversation_part +
    # list_runs) on its TTFT-critical first turn. The continuation-path
    # check is not moved behind the accepted event: the upfront hit returns
    # a direct replay/recovery response via _existing_chat_turn_response,
    # whose shape differs from the background _recover_duplicate_detached_stream
    # relay path — deferring it would change the duplicate-response contract.
    if (
        not is_new_conversation
        and not request.regenerate_after_user_part_id
        and not root_agent_switch_requested
        and not request.retry_failed_turn
    ):
        step_at = time.perf_counter()
        existing_response = await _existing_chat_response_payload(
            conversation_id,
            message_id,
            user_id=current_user.user_id,
        )
        stamp_preflight("dedup_replay_check", step_at)
        if existing_response is not None:
            await _cancel_and_drain_tasks(chat_setup_tasks)
            response = await _existing_chat_turn_lifecycle_response(
                lifecycle=lifecycle,
                existing_response=existing_response,
                stream=request.stream,
            )
            lifecycle.hand_off()
            return response

    if request.retry_failed_turn:
        try:
            accepted_run = await check_failed_turn_retry(
                conversation_id=conversation_id,
                message_id=message_id,
                user_id=current_user.user_id,
                accepted_request=accepted_request,
                completed_only=True,
            )
        except FailedTurnRetryRefused as exc:
            raise failed_turn_retry_http_error(exc, conversation_id=conversation_id, message_id=message_id) from exc
        completed_response = await _completed_retry_response(
            accepted_run=accepted_run,
            request=request,
            current_user=current_user,
            lifecycle=lifecycle,
            conversation_id=conversation_id,
            message_id=message_id,
            chat_setup_tasks=chat_setup_tasks,
        )
        if completed_response is not None:
            return completed_response

    # Existing conversations serialize normally. Origin-keyed creators also
    # serialize because a unique-key race can resolve two fresh requests to
    # the same row; only non-origin fresh conversations skip this guard.
    if _request_needs_conversation_turn_serialization(
        request,
        is_new_conversation=is_new_conversation,
        origin_id=origin_id,
    ):
        step_at = time.perf_counter()
        await _guard_conversation_turn_serialization(
            lifecycle=lifecycle,
            current_user=current_user,
            conversation_id=conversation_id,
            lock_ttl_sec=request_lock_ttl_sec,
        )
        stamp_preflight("turn_serialization_guard", step_at)
    if request.retry_failed_turn:
        # A retry answers the persisted message again instead of replaying
        # it; orphaned runs were reaped by the serialization guard above.
        step_at = time.perf_counter()
        try:
            accepted_run = await check_failed_turn_retry(
                conversation_id=conversation_id,
                message_id=message_id,
                user_id=current_user.user_id,
                accepted_request=accepted_request,
            )
        except FailedTurnRetryRefused as exc:
            raise failed_turn_retry_http_error(exc, conversation_id=conversation_id, message_id=message_id) from exc
        stamp_preflight("failed_turn_retry_check", step_at)

        completed_response = await _completed_retry_response(
            accepted_run=accepted_run,
            request=request,
            current_user=current_user,
            lifecycle=lifecycle,
            conversation_id=conversation_id,
            message_id=message_id,
            chat_setup_tasks=chat_setup_tasks,
        )
        if completed_response is not None:
            return completed_response

    return None


async def _chat_with_agent_impl(
    *,
    request: BaseAgentRequest,
    id: str,
    current_user: AuthenticatedPrincipal,
    credentials: HTTPAuthorizationCredentials | None,
    http_request: StarletteRequest | None = None,
    machine_scope_overrides: tuple[str, ...] | None = None,
    eval_environment: str | None = None,
    eval_tool_mocks: list[dict[str, Any]] | None = None,
    eval_guardrails_enabled: bool | None = None,
    experiment_id: str | None = None,
    allow_root_agent_switch: bool = False,
    request_started_at: float | None = None,
) -> Any:
    """Execute an agent with the given message (tenant-scoped, user or machine auth).

    User tokens propagate to downstream tools; machine principals run
    with tenant/user context only and use internal proxy auth where
    supported.
    """
    from framework.services.evaluation_tool_behavior_service import validate_saved_tool_mocks

    await validate_saved_tool_mocks(eval_tool_mocks)
    # Snapshot before any server-side enrichment mutates the request.
    accepted_request = accepted_chat_request(request)
    request_started_at = _request_start_stamp(request_started_at)
    from framework.evals.actor import principal_for_eval_environment

    current_user = principal_for_eval_environment(current_user, eval_environment=eval_environment)
    if eval_environment is not None and eval_guardrails_enabled is None:
        eval_guardrails_enabled = False
    preflight_started_at = time.perf_counter()
    # Preflight is the serial chain between request receipt and the concurrent
    # preparation gather: lock, auth, conversation resolution, dedup replay,
    # turn serialization. It is entirely on the TTFT path, so each serial
    # operation gets its own duration for identifying the expensive round trip.
    preflight_timings_ms: dict[str, float] = {}
    stamp_preflight = functools.partial(_stamp_preflight_step, preflight_timings_ms)

    _persisted_conversation_id: str | None = None
    lifecycle = _ExecutionLifecycle(tenant_name=current_user.tenant_name)
    chat_setup_tasks: list[asyncio.Task[Any]] = []
    try:
        accepted_machine_scopes = (MACHINE_AGENT_CHAT_SCOPE, *(machine_scope_overrides or ()))
        require_user_or_scoped_machine_principal_any(
            current_user,
            required_scopes=accepted_machine_scopes,
            detail="Machine token is missing required scope for agent chat execution.",
        )
        authenticated_request = None
        if has_runtime_scope_context(current_user):
            # Scoped availability is admission, not execution: reject an unknown
            # or denied UUID before reserving a request lock or stream slot.
            step_at = time.perf_counter()
            with eval_environment_scope(eval_environment), eval_environment_tool_catalog_scope(eval_environment):
                authenticated_request = await _init_authenticated_request(
                    current_user=current_user,
                    credentials=credentials,
                    agent_id=id,
                    timings_ms=preflight_timings_ms,
                )
            stamp_preflight("auth_and_agent", step_at)
        # Unscoped callers retain dedup-first admission before dependency loads.
        # ``message_id`` is always client-supplied, so even a first message (no
        # continuation token) is deduped: continuations key on their real
        # conversation id, first messages key on the new-thread namespace per
        # tenant. Without this a retried first message would skip the lock and
        # create a second conversation + double-bill.
        requested_conversation_id, message_id = extract_client_continuation_ids(request)
        request_lock_ttl_sec = DEFAULT_SSE_CONNECTION_TIMEOUT if request.stream else NON_STREAM_REQUEST_LOCK_TTL_SEC
        step_at = time.perf_counter()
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
        stamp_preflight("request_lock", step_at)
        if authenticated_request is None:
            step_at = time.perf_counter()
            with eval_environment_scope(eval_environment), eval_environment_tool_catalog_scope(eval_environment):
                authenticated_request = await _init_authenticated_request(
                    current_user=current_user,
                    credentials=credentials,
                    agent_id=id,
                    timings_ms=preflight_timings_ms,
                )
            stamp_preflight("auth_and_agent", step_at)
        user_settings, agent = authenticated_request
        user_settings = merge_runtime_effective_settings(user_settings, current_user)
        user_settings = _isolate_evaluation_settings(
            request,
            user_settings,
            is_evaluation=experiment_id is not None or eval_environment is not None,
        )
        requested_kb_ids = request.knowledge_bases
        apply_runtime_effective_resources_to_request(request, current_user)

        # User personalization must be set before the parallel gather below so
        # request-scoped extensions can read it. The built-in profile context is
        # carried by RuntimeContext and rendered only for direct invocations.
        # Required for the available_<r>s prompt blocks to resolve their
        # junction-grant query during the pre-LLM gather; without it the
        # LLM never sees the agent's skill/artifact/KB catalog. Pair with
        # ``set_agent_name`` so any LLM call made during the gather (e.g.
        # a prompt block that runs an LLM completion) attributes to this
        # agent — Agent.run will overwrite both at turn entry, but the
        # gather happens first.
        agent_db_id = _apply_chat_request_context(
            request=request,
            user_settings=user_settings,
            agent=agent,
            request_agent_id=id,
        )

        allowed_kb_ids_task = asyncio.create_task(
            resolve_requested_agent_knowledge_base_scope(
                agent_db_id=agent._db_agent_id,
                agent_name=agent.name,
                requested_kb_ids=requested_kb_ids,
                current_user=current_user,
                http_request=http_request,
                resolve_default_catalog=request.retrieval_mode != "tool_calls",
            )
        )
        artifact_types_task = asyncio.create_task(prime_tenant_artifact_types_best_effort(current_user.tenant_name))
        chat_setup_tasks = [allowed_kb_ids_task, artifact_types_task]

        allowed_kb_ids: list[str] | None = None
        if requested_kb_ids:
            # Non-empty KB selections can fail authorization; preserve the
            # contract that denied KBs reject before conversation access or
            # creation. Omitted/empty selections continue to overlap with
            # conversation resolution and are awaited before execution.
            step_at = time.perf_counter()
            allowed_kb_ids = await allowed_kb_ids_task
            await bind_knowledge_base_scope_authority(http_request, current_user)
            stamp_preflight("kb_scope_wait", step_at)
            set_knowledge_bases(allowed_kb_ids)

        # Prime per-tenant artifact-type cache so streaming middleware
        # buffers tenant-created XML tags. It is independent of conversation
        # resolution and prompt-context assembly, so it runs in parallel and
        # is awaited before the agent stream can be consumed.

        conversation_owner_user_id = _conversation_owner_for_turn(
            request,
            current_user=current_user,
            experiment_id=experiment_id,
        )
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
            origin_override=_chat_experiment_origin_override(experiment_id, eval_environment),
        )
        tool_preflight = _ToolPreflightState()
        # A fresh thread cannot have a goal, so reject invalid tool controls before creating it.
        # Continuations wait for the serialized goal snapshot below.
        if requested_conversation_id is None and origin_id is None and _request_needs_tool_validation(request):
            step_at = time.perf_counter()
            await _prepare_tool_preflight(
                None,
                state=tool_preflight,
                tool_catalog=agent,
                request=request,
                current_user=current_user,
                surface="chat",
            )
            stamp_preflight("tool_preflight", step_at)

        step_at = time.perf_counter()
        resolve_result, origin_sync_pending = await _resolve_chat_conversation(
            requested_conversation_id=requested_conversation_id,
            current_user=current_user,
            owner_user_id=conversation_owner_user_id,
            agent=agent,
            agent_db_id=agent_db_id,
            request=request,
            conv_metadata=conv_metadata,
            origin_type=origin_type,
            origin_id=origin_id,
            origin_metadata=origin_metadata,
            access_grants=access_grants,
            context_refs=context_refs,
            allow_root_agent_switch=allow_root_agent_switch,
            tool_preflight=tool_preflight,
            experiment_id=experiment_id,
        )
        stamp_preflight("resolve_conversation", step_at)
        is_new_conversation = resolve_result.was_created
        conversation = resolve_result.conversation
        _require_experiment_conversation_origin(
            conversation,
            experiment_id=experiment_id,
        )
        conversation_id = conversation.id
        previous_agent_id = getattr(conversation, "agent_id", None)
        root_agent_switch_requested = (
            not is_new_conversation and allow_root_agent_switch and previous_agent_id != agent_db_id
        )
        # Detailed debug capture (phase-trace rows + durable LLM request
        # snapshots) is opt-in: only when the request explicitly asks for it.
        # The same effective flag propagates to
        # the snapshot recorder at the LLM choke point via the request-scoped
        # contextvar, which the detached run + sub-agent tasks inherit.
        persist_trace_phases = request.debug
        request_debug_capture.set(persist_trace_phases)
        tag_span("conversation_id", conversation_id)
        accepted_request = accepted_execution_request(accepted_request, agent, user_settings, current_user.user_id)
        existing_response = await _replay_or_serialize_chat_turn(
            request=request,
            current_user=current_user,
            lifecycle=lifecycle,
            conversation_id=conversation_id,
            message_id=message_id,
            is_new_conversation=is_new_conversation,
            root_agent_switch_requested=root_agent_switch_requested,
            origin_id=origin_id,
            request_lock_ttl_sec=request_lock_ttl_sec,
            chat_setup_tasks=chat_setup_tasks,
            accepted_request=accepted_request,
            stamp_preflight=stamp_preflight,
        )
        if existing_response is not None:
            return existing_response

        # Only tool-control requests need goal visibility before stream acceptance.
        # Ordinary turns keep the goal read on the detached preparation path.
        step_at = time.perf_counter()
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
        stamp_preflight("tool_preflight_sync", step_at)

        if not requested_kb_ids:
            await bind_knowledge_base_scope_authority(http_request, current_user)
            if not request.stream:
                allowed_kb_ids = await allowed_kb_ids_task
                if allowed_kb_ids is not None:
                    set_knowledge_bases(allowed_kb_ids)

        validate_applied_chat_configuration_changes(
            request=request,
            previous_agent_id=previous_agent_id,
            target_agent_id=agent_db_id,
            root_agent_switch_requested=root_agent_switch_requested,
        )

        # Retarget only after validation. Timeline notices are saved with the
        # prepared user message below, after any regeneration replacement.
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

        _reject_response_variants_without_stream(request)
        await _settle_regenerated_turn(
            request, conversation_id=conversation_id, is_new_conversation=is_new_conversation, current_user=current_user
        )

        if request.stream:
            runtime_call_id = _runtime_call_id(request, "agent")
            lifecycle.runtime_call_id = runtime_call_id
            background_lock_lease = lifecycle.lock_lease

            async def _run_stream_after_accepted(relay: _DetachedSseRelay) -> None:
                turn_state = _ChatTurnState()
                consume_started = False
                resources = contextlib.AsyncExitStack()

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

                async def _publish_wait_status() -> None:
                    await relay.publish(
                        stream_progress_event(
                            conversation_id=conversation_id,
                            root_call_id=runtime_call_id,
                            phase=_ROOT_TURN_WAIT_STATUS_PHASE,
                            status=_ROOT_TURN_WAIT_STATUS,
                        )
                    )

                async def _prepare_turn(
                    turn_conversation: ConversationData, admitted_input: AdmittedChatInput
                ) -> ChatRunPreparation:
                    background_allowed_kb_ids = allowed_kb_ids
                    if not requested_kb_ids:
                        background_allowed_kb_ids = await allowed_kb_ids_task
                        if background_allowed_kb_ids is not None:
                            set_knowledge_bases(background_allowed_kb_ids)
                    return await _prepare_agent_chat_run(
                        request=request,
                        current_user=current_user,
                        agent=agent,
                        request_agent_id=id,
                        agent_db_id=agent_db_id,
                        user_settings=user_settings,
                        allowed_kb_ids=background_allowed_kb_ids,
                        conversation=turn_conversation,
                        conversation_id=conversation_id,
                        prepared_active_goal=tool_preflight.prepared_active_goal,
                        message_id=message_id,
                        is_new_conversation=is_new_conversation,
                        origin_type=origin_type,
                        origin_metadata=origin_metadata,
                        root_call_id=runtime_call_id,
                        preparation_progress_callback=_publish_preparation_progress,
                        preflight_started_at=preflight_started_at,
                        preflight_timings_ms=preflight_timings_ms,
                        eval_environment=eval_environment,
                        eval_tool_mocks=eval_tool_mocks,
                        admitted_input=admitted_input,
                    )

                async def _publish_run_accepted(run_id: str) -> None:
                    await relay.publish(
                        stream_run_started_event(
                            conversation_id=conversation_id,
                            root_call_id=runtime_call_id,
                            conversation_run_id=run_id,
                        )
                    )

                try:
                    await _ensure_runtime_call_id_available(runtime_call_id)
                    prepared_run, turn_lease, turn_token = await _admit_and_prepare_chat_turn(
                        state=turn_state,
                        resources=resources,
                        lifecycle=lifecycle,
                        request=request,
                        current_user=current_user,
                        agent=agent,
                        agent_db_id=agent_db_id,
                        conversation=conversation,
                        is_new_conversation=is_new_conversation,
                        message_id=message_id,
                        root_call_id=runtime_call_id,
                        origin_type=origin_type,
                        eval_environment=eval_environment,
                        accepted_request=accepted_request,
                        prepare=_prepare_turn,
                        on_wait=_publish_wait_status,
                        on_accepted=_publish_run_accepted,
                    )
                    conversation_run_id = turn_state.run_id
                    budget_warning_preflight = await capture_preflight(
                        current_user.tenant_name,
                        current_user.user_id,
                    )
                    await persist_applied_chat_configuration_changes_best_effort(
                        request=request,
                        conversation_id=conversation_id,
                        message_id=message_id,
                        target_agent=agent,
                        persist_root_agent=is_new_conversation or root_agent_switch_requested,
                        persist_model=True,
                        regenerated_root_agent_event=prepared_run.regenerated_root_agent_event,
                    )
                    await artifact_types_task
                    prepared_run.request_context.tool_approval_policies = tool_preflight.approval_policy_context
                    prepared_run.request_context.owner_pre_authorized_tools = _bind_tool_pre_authorizations(
                        request, current_user
                    )
                    _schedule_auto_title_if_needed(
                        prepared_run,
                        conversation=conversation,
                        user_settings=user_settings,
                        is_regeneration=request.regenerate_after_user_part_id is not None or request.retry_failed_turn,
                    )
                    kwargs = _build_runtime_kwargs(
                        request,
                        user_id=current_user.user_id,
                        show_reasoning=user_settings["general"]["showReasoning"],
                        include_capability_overrides=True,
                        include_llm_overrides=True,
                    )
                    # Reserve variant slots before guardrails so the prompt
                    # verdict can reach every variant's assistant seq, not just
                    # the one that inherits the turn's root_call_id.
                    compare_slots = (
                        None
                        if request.response_variants is None
                        else await _allocate_compare_variant_slots(
                            response_variants=request.response_variants,
                            turn_root_call_id=runtime_call_id,
                            conversation_id=conversation_id,
                            base_initial_seq=prepared_run.initial_seq,
                            base_request_context=prepared_run.request_context,
                            resources=resources,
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
                        target_user_seq=prepared_run.user_seq,
                        target_assistant_seq=prepared_run.initial_seq,
                        model_policy_overlay=runtime_model_policy_overlay(current_user),
                        variant_targets=(
                            () if compare_slots is None else _compare_variant_guardrail_targets(compare_slots)
                        ),
                        eval_guardrails_enabled=eval_guardrails_enabled,
                    )
                    dispatch_ms = _record_agent_run_dispatch_latency(
                        prepared_run.request_context,
                        request_started_at=request_started_at,
                    )
                    logger.info(
                        f"[Latency] chat request_to_agent_run_ms={dispatch_ms:.1f} "
                        f"conversation_id={conversation_id} root_call_id={runtime_call_id}"
                    )

                    _build_variant_run = functools.partial(
                        _build_chat_variant_run,
                        agent=agent,
                        request=request,
                        prepared_run=prepared_run,
                        conversation_id=conversation_id,
                        message_id=message_id,
                        persist_trace_phases=persist_trace_phases,
                        request_started_at=request_started_at,
                        guardrail_execution_plan=guardrail_execution_plan,
                        conversation_run_id=conversation_run_id,
                    )

                    event_generator = _build_turn_event_generator(
                        slots=compare_slots,
                        turn_root_call_id=runtime_call_id,
                        base_initial_seq=prepared_run.initial_seq,
                        base_request_context=prepared_run.request_context,
                        base_kwargs=kwargs,
                        agent_default_model=agent.config.llm_config["model"],
                        build_run=_build_variant_run,
                        turn_cancellation_token=turn_token,
                    )
                    consume_started = True
                    goal_review_target = _GoalReviewTarget(
                        prepared_run.active_goal_id,
                        prepared_run.active_goal_version,
                    )
                    await _consume_detached_chat_stream(
                        event_generator=_serialized_chat_run(
                            conversation_id=conversation_id,
                            event_generator=event_generator,
                            turn_lease=turn_lease,
                            request_context=prepared_run.request_context,
                            goal_review_target=goal_review_target,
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
                        active_goal_target=goal_review_target,
                        budget_warning_preflight=budget_warning_preflight,
                    )
                except BaseException as exc:
                    if consume_started:
                        raise
                    # Preflight failed before (or while) the run row was created;
                    # free the conversation-turn lock so the retry isn't blocked.
                    await lifecycle.release_conversation_turn_lock()
                    await _cancel_and_drain_tasks(chat_setup_tasks)
                    if isinstance(exc, (asyncio.CancelledError, OperationCancelled)):
                        cleanup = asyncio.create_task(
                            _cancel_preflight_detached_stream(
                                relay=relay,
                                root_call_id=runtime_call_id,
                                lock_lease=background_lock_lease,
                                conversation_run_id=turn_state.run_id,
                            )
                        )
                        with contextlib.suppress(asyncio.CancelledError):
                            await asyncio.shield(cleanup)
                        if isinstance(exc, asyncio.CancelledError):
                            raise
                        return
                    if isinstance(exc, HTTPException) and _is_duplicate_user_message_error(exc):
                        recovered = await _recover_duplicate_detached_stream(
                            relay=relay,
                            conversation_id=conversation_id,
                            message_id=message_id,
                            root_call_id=runtime_call_id,
                            user_id=current_user.user_id,
                            lock_lease=background_lock_lease,
                        )
                        if recovered:
                            return
                    await _fail_preflight_detached_stream(
                        relay=relay,
                        conversation_id=conversation_id,
                        root_call_id=runtime_call_id,
                        lock_lease=background_lock_lease,
                        conversation_run_id=turn_state.run_id,
                        user_message_persisted=turn_state.input_persisted,
                        exc=exc,
                    )
                finally:
                    # The consumer or the failure path above settled the run; release its turn.
                    await resources.aclose()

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
                sse_lease=lifecycle.take_sse_lease(),
            )
            lifecycle.hand_off()
            return response

        lifecycle.runtime_call_id = _runtime_call_id(request, "agent")
        await _ensure_runtime_call_id_available(lifecycle.runtime_call_id)
        lifecycle.execution_resources = contextlib.AsyncExitStack()
        turn_state = _ChatTurnState()

        async def _prepare_turn(
            turn_conversation: ConversationData, admitted_input: AdmittedChatInput
        ) -> ChatRunPreparation:
            return await _prepare_agent_chat_run(
                request=request,
                current_user=current_user,
                agent=agent,
                request_agent_id=id,
                agent_db_id=agent_db_id,
                user_settings=user_settings,
                allowed_kb_ids=allowed_kb_ids,
                conversation=turn_conversation,
                conversation_id=conversation_id,
                prepared_active_goal=tool_preflight.prepared_active_goal,
                message_id=message_id,
                is_new_conversation=is_new_conversation,
                origin_type=origin_type,
                origin_metadata=origin_metadata,
                root_call_id=lifecycle.runtime_call_id,
                preflight_started_at=preflight_started_at,
                preflight_timings_ms=preflight_timings_ms,
                eval_environment=eval_environment,
                eval_tool_mocks=eval_tool_mocks,
                admitted_input=admitted_input,
            )

        try:
            prepared_run, turn_lease, turn_token = await _admit_and_prepare_chat_turn(
                state=turn_state,
                resources=lifecycle.execution_resources,
                lifecycle=lifecycle,
                request=request,
                current_user=current_user,
                agent=agent,
                agent_db_id=agent_db_id,
                conversation=conversation,
                is_new_conversation=is_new_conversation,
                message_id=message_id,
                root_call_id=lifecycle.runtime_call_id,
                origin_type=origin_type,
                eval_environment=eval_environment,
                accepted_request=accepted_request,
                prepare=_prepare_turn,
            )
            budget_warning_preflight = await capture_preflight(
                current_user.tenant_name,
                current_user.user_id,
            )
            await persist_applied_chat_configuration_changes_best_effort(
                request=request,
                conversation_id=conversation_id,
                message_id=message_id,
                target_agent=agent,
                persist_root_agent=is_new_conversation or root_agent_switch_requested,
                persist_model=True,
                regenerated_root_agent_event=prepared_run.regenerated_root_agent_event,
            )
        except HTTPException as exc:
            replay_duplicate = (
                not request.regenerate_after_user_part_id
                and not root_agent_switch_requested
                and _is_duplicate_user_message_error(exc)
            )
            existing_response = (
                await _existing_chat_response_payload(
                    conversation_id,
                    message_id,
                    user_id=current_user.user_id,
                )
                if replay_duplicate
                else None
            )
            if existing_response is None:
                raise
            await lifecycle.fail(status="failed", error_info=_error_info(exc, lifecycle.runtime_call_id))
            await lifecycle.release_lock_if_unhanded()
            await _cancel_and_drain_tasks(chat_setup_tasks)
            response = await _existing_chat_turn_lifecycle_response(
                lifecycle=lifecycle,
                existing_response=existing_response,
                stream=request.stream,
            )
            lifecycle.hand_off()
            return response
        finally:
            if turn_state.input_persisted:
                _persisted_conversation_id = conversation_id
        await artifact_types_task
        prepared_run.request_context.tool_approval_policies = tool_preflight.approval_policy_context
        prepared_run.request_context.owner_pre_authorized_tools = _bind_tool_pre_authorizations(request, current_user)

        kwargs = _build_runtime_kwargs(
            request,
            user_id=current_user.user_id,
            show_reasoning=user_settings["general"]["showReasoning"],
            include_capability_overrides=True,
            include_llm_overrides=True,
        )
        guardrail_execution_plan = await prepare_prompt_guardrails(
            tenant=current_user.tenant_name,
            user_id=current_user.user_id,
            agent_id=agent._db_agent_id,
            conversation_id=conversation_id,
            message_id=message_id,
            root_call_id=lifecycle.runtime_call_id,
            run_id=lifecycle.run_id,
            user_text=request.message,
            target_user_seq=prepared_run.user_seq,
            target_assistant_seq=prepared_run.initial_seq,
            model_policy_overlay=runtime_model_policy_overlay(current_user),
            eval_guardrails_enabled=eval_guardrails_enabled,
        )
        dispatch_ms = _record_agent_run_dispatch_latency(
            prepared_run.request_context,
            request_started_at=request_started_at,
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
            cancellation_token=turn_token,
            conversation_id=conversation_id,
            request_started_at=request_started_at,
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
            guardrail_user_prompt=request.message,
            **kwargs,
        )

        _schedule_auto_title_if_needed(
            prepared_run,
            conversation=conversation,
            user_settings=user_settings,
            is_regeneration=request.regenerate_after_user_part_id is not None or request.retry_failed_turn,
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
                budget_warning_preflight=budget_warning_preflight,
                tenant_id=current_user.tenant_name,
                user_id=current_user.user_id,
            )

        async def _build_in_progress_response() -> dict[str, Any]:
            response = await _existing_chat_response_payload(
                conversation_id,
                message_id,
                user_id=current_user.user_id,
            )
            if response is None:
                raise RuntimeError(
                    f"Accepted chat turn is missing its persisted response "
                    f"(conversation_id={conversation_id}, message_id={message_id})"
                )
            return response

        async def _cancel_experiment_run() -> None:
            await cancel_active_runs_for_conversation(
                conversation_id,
                tenant=current_user.tenant_name,
                user_id=current_user.user_id,
                origin_type=EXPERIMENT_ORIGIN_TYPE,
            )

        goal_review_target = _GoalReviewTarget(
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
                conversation_id=conversation_id,
                event_generator=event_generator,
                turn_lease=turn_lease,
                request_context=prepared_run.request_context,
                goal_review_target=goal_review_target,
            ),
            schedule_memory=prepared_run.schedule_memory,
            persist_error_on_failure=True,
            cancelled_message="Agent chat request was cancelled.",
            build_non_stream_response=_build_chat_response,
            detached_description=f"detached chat execution {conversation_id}",
            build_in_progress_response=(
                _build_in_progress_response if prepared_run.request_context.automated else None
            ),
            build_accepted_response=_accepted_chat_response_builder(
                registered=turn_state.completion_callback_registered,
                conversation_id=conversation_id,
                run_id=lifecycle.run_id,
            ),
            include_trace_phases=request.debug,
            active_goal_id=prepared_run.active_goal_id,
            active_goal_version=prepared_run.active_goal_version,
            goal_review_target=goal_review_target,
            cancel_on_request_cancel=_cancel_experiment_run if experiment_id is not None else None,
        )

    except (asyncio.CancelledError, OperationCancelled) as exc:
        await _cancel_and_drain_tasks(chat_setup_tasks)
        # After handoff the run outlives this request: the detached consumer
        # (stream) or the shielded execution task (non-stream) owns
        # finalization, so a client disconnect must not mark it cancelled.
        await _fail_unhanded_chat_turn(lifecycle, status="cancelled", error_info=None)
        if isinstance(exc, OperationCancelled):
            return await _chat_response_payload(
                events=[],
                conversation_id=conversation_id,
                message_id=message_id,
                root_call_id=lifecycle.runtime_call_id,
                run_status="cancelled",
                error_info=None,
                origin_metadata=origin_metadata,
            )
        raise
    except (PromptConfigReadTimeout, RequestLockUnavailable) as exc:
        await _cancel_and_drain_tasks(chat_setup_tasks)
        await _fail_unhanded_chat_turn(
            lifecycle, status="failed", error_info=_error_info(exc, lifecycle.runtime_call_id)
        )
        raise
    except HTTPException as http_exc:
        await _cancel_and_drain_tasks(chat_setup_tasks)
        await _fail_unhanded_chat_turn(
            lifecycle,
            status="failed",
            error_info=_error_info(http_exc, lifecycle.runtime_call_id),
            error_conversation_id=_persisted_conversation_id,
            error_type=type(http_exc).__name__,
            error_message=_http_exception_message(http_exc),
        )
        raise
    except HistoryBudgetExceeded as exc:
        await _cancel_and_drain_tasks(chat_setup_tasks)
        # Surface as 413 Payload Too Large rather than a generic 500 so callers
        # can distinguish "the model can't fit one message" from a server bug.
        detail = _history_budget_error_detail(exc)
        await _fail_unhanded_chat_turn(
            lifecycle,
            status="failed",
            error_info=_error_info(exc, lifecycle.runtime_call_id),
            error_conversation_id=_persisted_conversation_id,
            error_type="HistoryBudgetExceeded",
            error_message=detail,
        )
        raise HTTPException(status_code=413, detail=detail) from exc
    except Exception as e:
        await _cancel_and_drain_tasks(chat_setup_tasks)
        retryable_registry_error = isinstance(e, (TenantBootstrapDeferred, AgentRegistryUnavailable))
        if not retryable_registry_error:
            logger.exception("Error chatting with agent")
        await _fail_unhanded_chat_turn(
            lifecycle,
            status="failed",
            error_info=_error_info(e, lifecycle.runtime_call_id),
            error_conversation_id=_persisted_conversation_id,
            error_type=type(e).__name__,
            error_message=str(e),
        )
        if retryable_registry_error:
            # Keep the app's retryable 503 contract after releasing execution resources.
            raise
        raise HTTPException(status_code=500, detail="Internal error") from e
