# pyright: reportArgumentType=false
"""Chat entry points for HTTP, channel, MCP and evaluation adapters."""

import asyncio
from collections.abc import Callable
import contextlib
from dataclasses import dataclass
import functools
import time
from typing import Any

from fastapi import HTTPException
from fastapi.security import HTTPAuthorizationCredentials
from starlette.requests import Request as StarletteRequest

from agentflow_core.agent_registry_errors import AgentRegistryUnavailable
from agentflow_core.agents.conversation_memory import (
    HistoryBudgetExceeded,
)
from agentflow_core.app import agent_start_service
from agentflow_core.app.agent_run_callbacks import _accepted_chat_response_builder
from agentflow_core.app.agent_start_service import (
    _ROOT_TURN_WAIT_STATUS,
    _ROOT_TURN_WAIT_STATUS_PHASE,
    NON_STREAM_REQUEST_LOCK_TTL_SEC,
    _acquire_request_lock_and_slot,
    _admit_and_prepare_chat_turn,
    _apply_chat_request_context,
    _chat_request_lock_conversation_id,
    _chat_response_payload,
    _ChatTurnState,
    _conversation_creation_payload_from_request,
    _conversation_owner_for_turn,
    _error_info,
    _ExecutionLifecycle,
    _existing_chat_turn_lifecycle_response,
    _fail_unhanded_chat_turn,
    _history_budget_error_detail,
    _http_exception_message,
    _is_duplicate_user_message_error,
    _managed_access_grant_sources_for_request,
    _record_agent_run_dispatch_latency,
    _reject_response_variants_without_stream,
    _request_needs_conversation_turn_serialization,
    _request_start_stamp,
    _require_experiment_conversation_origin,
    _schedule_auto_title_if_needed,
    _serialized_chat_run,
    _settle_regenerated_turn,
    _stamp_preflight_step,
    _switch_conversation_agent_for_turn,
    build_runtime_kwargs,
    complete_tool_preflight_and_origin_sync,
    execute_prepared_run,
    guard_conversation_turn_serialization,
    init_authenticated_request,
)
from agentflow_core.app.agent_tool_preflight import (
    _bind_tool_pre_authorizations,
    _prepare_tool_preflight,
    _request_needs_tool_validation,
    _ToolPreflightState,
)
from agentflow_core.app.api_errors import ApiError
from agentflow_core.app.chat_only_access import require_callback_allowed
from agentflow_core.app.compare_variant_turns import (
    allocate_compare_variant_slots,
    build_chat_variant_run,
    build_turn_event_generator,
    compare_variant_guardrail_targets,
)
from agentflow_core.app.conversations.budget_warning_service import (
    capture_preflight,
)
from agentflow_core.app.conversations.failed_turn_retry import FailedTurnRetryRefused, check_failed_turn_retry
from agentflow_core.app.domain_errors import domain_http_exception
from agentflow_core.app.endpoints.agent_lab_dispatch import require_agent_lab_credentials, require_agent_lab_dispatch
from agentflow_core.app.endpoints.cancellation import cancel_active_runs_for_conversation
from agentflow_core.app.endpoints.chat_configuration_events import (
    persist_applied_chat_configuration_changes_best_effort,
    validate_applied_chat_configuration_changes,
)
from agentflow_core.app.endpoints.chat_preparation import (
    AdmittedChatInput,
    ChatRunPreparation,
    _cancel_and_drain_tasks,
    prepare_agent_chat_run,
)
from agentflow_core.app.endpoints.chat_replay import existing_chat_response_payload
from agentflow_core.app.endpoints.detached_stream import (
    _cancel_preflight_detached_stream,
    _DetachedSseRelay,
    _fail_preflight_detached_stream,
    _recover_duplicate_detached_stream,
    consume_detached_chat_stream,
    start_detached_agent_events,
)
from agentflow_core.app.endpoints.execution_principal import get_execution_principal
from agentflow_core.app.endpoints.failed_turn_retry import (
    accepted_chat_request,
    accepted_execution_request,
    failed_turn_retry_http_error,
)
from agentflow_core.app.endpoints.knowledge_base_scope import (
    bind_knowledge_base_scope_authority,
    resolve_requested_agent_knowledge_base_scope,
)
from agentflow_core.app.endpoints.principal_guards import (
    MACHINE_AGENT_CHAT_SCOPE,
    require_user_or_scoped_machine_principal_any,
)
from agentflow_core.app.endpoints.shared import ERROR_CODE_DUPLICATE_IN_FLIGHT, BaseAgentRequest, logger
from agentflow_core.app.endpoints.sse_event_shapes import (
    stream_accepted_event,
    stream_progress_event,
    stream_run_started_event,
)
from agentflow_core.app.evaluation_tool_behavior import validate_saved_tool_mocks
from agentflow_core.app.middleware.tracing_middleware import REQUEST_RECEIVED_AT_SCOPE_KEY
from agentflow_core.app.runtime_call_ids import ensure_runtime_call_id_available
from agentflow_core.bootstrap.tenant_bootstrap import TenantBootstrapDeferred
from agentflow_core.cancellation import (
    OperationCancelled,
)
from agentflow_core.context.tool_context import (
    set_knowledge_bases,
)
from agentflow_core.database.base import (
    EXPERIMENT_ORIGIN_TYPE,
    ConversationData,
)
from agentflow_core.database.proposed_assignments import runs_evaluated_setup
from agentflow_core.domain_errors import DomainOperationError
from agentflow_core.error_codes import ErrorCode
from agentflow_core.evals.context import EvalChatContext, eval_environment_scope, eval_environment_tool_catalog_scope
from agentflow_core.execution.request_lock import (
    RequestLockUnavailable,
)
from agentflow_core.execution.request_preparation import (
    _isolate_evaluation_settings,
)
from agentflow_core.execution.scoped_runtime import (
    apply_runtime_effective_resources_to_request,
    has_runtime_scope_context,
    merge_runtime_effective_settings,
    runtime_model_policy_overlay,
)
from agentflow_core.guardrails.prompt_block import prepare_prompt_guardrails
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.llm.reasoning import (
    ReasoningNotSupportedError,
)
from agentflow_core.observability import runtime_events
from agentflow_core.observability.tracing import tag_span
from agentflow_core.prompts.block_registry import prompt_block_registry
from agentflow_core.prompts.prompt_config_service import PromptConfigReadTimeout
from agentflow_core.streaming.agent_events import AgentDelivery
from agentflow_core.streaming.artifact_parsers import prime_tenant_artifact_types_best_effort
from agentflow_core.streaming.response import DEFAULT_SSE_CONNECTION_TIMEOUT

# Import execution utilities directly
from agentflow_core.utils.kwargs_utils import (
    build_call_id,
    extract_client_continuation_ids,
)


async def start_agent_chat(
    request: BaseAgentRequest,
    *,
    id: str,
    current_user: AuthenticatedPrincipal,
    credentials: HTTPAuthorizationCredentials | None = None,
    http_request: StarletteRequest | None = None,
    delivery: AgentDelivery | None = None,
) -> Any:
    """Start a tenant-scoped turn with native results unless a delivery adapter is supplied.

    Streaming callers own and close AgentEventStream. A registered callback
    returns CallbackChatAccepted; completed non-stream calls return their receipt.
    """
    require_callback_allowed(current_user, request.callback_url)
    current_user = await get_execution_principal(http_request, current_user)
    return await execute_agent_chat(
        delivery=delivery,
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


def _chat_experiment_origin_override(
    experiment_id: str | None,
    eval_environment: str | None,
    *,
    skill_preview_draft_id: str | None = None,
    skill_preview_draft_conversation_id: str | None = None,
) -> tuple[str, str, dict[str, Any]] | None:
    if experiment_id is None:
        return None
    metadata: dict[str, Any] = {"surface": "internal_eval"}
    if eval_environment is not None:
        metadata["eval_environment"] = eval_environment
    if skill_preview_draft_id is not None:
        metadata["skill_preview_draft_id"] = skill_preview_draft_id
        metadata["skill_preview_draft_conversation_id"] = skill_preview_draft_conversation_id
    return EXPERIMENT_ORIGIN_TYPE, experiment_id, metadata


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
    agent_db_id: str,
    stamp_preflight: Callable[[str, float], None],
    delivery: AgentDelivery | None = None,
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
        existing_response = await existing_chat_response_payload(
            conversation_id,
            message_id,
            user_id=current_user.user_id,
        )
        stamp_preflight("dedup_replay_check", step_at)
        if existing_response is not None:
            await _cancel_and_drain_tasks(chat_setup_tasks)
            response = await _existing_chat_turn_lifecycle_response(
                delivery=delivery,
                lifecycle=lifecycle,
                existing_response=existing_response,
                stream=request.stream,
            )
            lifecycle.hand_off()
            return response

    if request.retry_failed_turn:
        try:
            await check_failed_turn_retry(
                conversation_id=conversation_id,
                message_id=message_id,
                user_id=current_user.user_id,
                agent_id=agent_db_id,
                accepted_request=accepted_request,
                preflight_only=True,
            )
        except FailedTurnRetryRefused as exc:
            raise failed_turn_retry_http_error(exc, conversation_id=conversation_id, message_id=message_id) from exc

    # Existing conversations serialize normally. Origin-keyed creators also
    # serialize because a unique-key race can resolve two fresh requests to
    # the same row; only non-origin fresh conversations skip this guard.
    if _request_needs_conversation_turn_serialization(
        request,
        is_new_conversation=is_new_conversation,
        origin_id=origin_id,
    ):
        step_at = time.perf_counter()
        await guard_conversation_turn_serialization(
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
            await check_failed_turn_retry(
                conversation_id=conversation_id,
                message_id=message_id,
                user_id=current_user.user_id,
                agent_id=agent_db_id,
                accepted_request=accepted_request,
            )
        except FailedTurnRetryRefused as exc:
            raise failed_turn_retry_http_error(exc, conversation_id=conversation_id, message_id=message_id) from exc
        stamp_preflight("failed_turn_retry_check", step_at)

    return None


@runs_evaluated_setup
async def execute_agent_chat(
    *,
    request: BaseAgentRequest,
    id: str,
    current_user: AuthenticatedPrincipal,
    credentials: HTTPAuthorizationCredentials | None,
    http_request: StarletteRequest | None = None,
    machine_scope_overrides: tuple[str, ...] | None = None,
    evaluation: EvalChatContext = EvalChatContext(),
    allow_root_agent_switch: bool = False,
    request_started_at: float | None = None,
    delivery: AgentDelivery | None = None,
) -> Any:
    """Execute an agent with the given message (tenant-scoped, user or machine auth).

    User tokens propagate to downstream tools; machine principals run
    with tenant/user context only and use internal proxy auth where
    supported.
    """
    return await _ChatExecution(
        request=request,
        id=id,
        current_user=current_user,
        credentials=credentials,
        http_request=http_request,
        machine_scope_overrides=machine_scope_overrides,
        evaluation=evaluation,
        allow_root_agent_switch=allow_root_agent_switch,
        request_started_at=request_started_at,
        delivery=delivery,
    ).execute()


@dataclass(eq=False, repr=False)
class _ChatExecution:
    """Manage one chat request from admission through replay, direct execution or stream handoff."""

    request: BaseAgentRequest
    id: str
    current_user: AuthenticatedPrincipal
    credentials: HTTPAuthorizationCredentials | None
    http_request: StarletteRequest | None
    machine_scope_overrides: tuple[str, ...] | None
    evaluation: EvalChatContext
    allow_root_agent_switch: bool
    request_started_at: float | None
    delivery: AgentDelivery | None

    async def execute(self) -> Any:
        if self.evaluation.tool_mocks:
            await validate_saved_tool_mocks(self.evaluation.tool_mocks)
        # Snapshot before any server-side enrichment mutates the request.
        self.accepted_request = accepted_chat_request(self.request)
        self.submitted_request = self.request.model_copy(deep=True)
        self.request_started_at = _request_start_stamp(self.request_started_at)
        self.preflight_started_at = time.perf_counter()
        # Preflight is the serial chain between request receipt and the concurrent
        # preparation gather: lock, auth, conversation resolution, dedup replay,
        # turn serialization. It is entirely on the TTFT path, so each serial
        # operation gets its own duration for identifying the expensive round trip.
        self.preflight_timings_ms: dict[str, float] = {}
        self.stamp_preflight = functools.partial(_stamp_preflight_step, self.preflight_timings_ms)

        self._persisted_conversation_id: str | None = None
        self.lifecycle = _ExecutionLifecycle(tenant_name=self.current_user.tenant_name)
        self.chat_setup_tasks: list[asyncio.Task[Any]] = []
        try:
            await self._authenticate_and_lock()
            await self._start_setup()
            existing_response = await self._resolve_conversation()
            if existing_response is not None:
                return existing_response

            await self._complete_preflight()
            if self.request.stream:
                return await self._start_stream()
            return await self._run_non_stream()

        except (asyncio.CancelledError, OperationCancelled) as exc:
            await _cancel_and_drain_tasks(self.chat_setup_tasks)
            # After handoff the run outlives this request: the detached consumer
            # (stream) or the shielded execution task (non-stream) owns
            # finalization, so a client disconnect must not mark it cancelled.
            await _fail_unhanded_chat_turn(self.lifecycle, status="cancelled", error_info=None)
            if isinstance(exc, OperationCancelled):
                return await _chat_response_payload(
                    events=[],
                    conversation_id=self.conversation_id,
                    message_id=self.message_id,
                    root_call_id=self.lifecycle.runtime_call_id,
                    run_status="cancelled",
                    error_info=None,
                    origin_metadata=self.origin_metadata,
                )
            raise
        except (PromptConfigReadTimeout, RequestLockUnavailable) as exc:
            await _cancel_and_drain_tasks(self.chat_setup_tasks)
            await _fail_unhanded_chat_turn(
                self.lifecycle, status="failed", error_info=_error_info(exc, self.lifecycle.runtime_call_id)
            )
            raise
        except (HTTPException, ApiError, DomainOperationError) as http_exc:
            await _cancel_and_drain_tasks(self.chat_setup_tasks)
            await _fail_unhanded_chat_turn(
                self.lifecycle,
                status="failed",
                error_info=_error_info(http_exc, self.lifecycle.runtime_call_id),
                error_conversation_id=self._persisted_conversation_id,
                error_type=http_exc.error_type
                if isinstance(http_exc, DomainOperationError)
                else type(http_exc).__name__,
                error_message=str(http_exc)
                if isinstance(http_exc, DomainOperationError)
                else _http_exception_message(http_exc),
            )
            if isinstance(http_exc, DomainOperationError):
                raise domain_http_exception(http_exc) from http_exc
            raise
        except HistoryBudgetExceeded as exc:
            await _cancel_and_drain_tasks(self.chat_setup_tasks)
            # Surface as 413 Payload Too Large rather than a generic 500 so callers
            # can distinguish "the model can't fit one message" from a server bug.
            detail = _history_budget_error_detail(exc)
            await _fail_unhanded_chat_turn(
                self.lifecycle,
                status="failed",
                error_info=_error_info(exc, self.lifecycle.runtime_call_id),
                error_conversation_id=self._persisted_conversation_id,
                error_type="HistoryBudgetExceeded",
                error_message=detail,
            )
            raise ApiError(413, ErrorCode.REQUEST_TOO_LARGE, detail) from exc
        except Exception as e:
            await _cancel_and_drain_tasks(self.chat_setup_tasks)
            retryable_registry_error = isinstance(e, (TenantBootstrapDeferred, AgentRegistryUnavailable))
            if not retryable_registry_error:
                runtime_events.log_chat_execution_failed(logger, exc_info=True)
            await _fail_unhanded_chat_turn(
                self.lifecycle,
                status="failed",
                error_info=_error_info(e, self.lifecycle.runtime_call_id),
                error_conversation_id=self._persisted_conversation_id,
                error_type=type(e).__name__,
                error_message=str(e),
            )
            if retryable_registry_error or isinstance(e, ReasoningNotSupportedError):
                # Preserve expected admission errors after rightful failure cleanup.
                raise
            raise ApiError(500, ErrorCode.AGENT_CHAT_FAILED, "Internal error") from e

    async def _authenticate_and_lock(self) -> None:
        accepted_machine_scopes = (MACHINE_AGENT_CHAT_SCOPE, *(self.machine_scope_overrides or ()))
        require_user_or_scoped_machine_principal_any(
            self.current_user,
            required_scopes=accepted_machine_scopes,
            detail="Machine token is missing required scope for agent chat execution.",
        )
        authenticated_request = None
        if has_runtime_scope_context(self.current_user):
            # Scoped availability is admission, not execution: reject an unknown
            # or denied UUID before reserving a request lock or stream slot.
            step_at = time.perf_counter()
            with (
                eval_environment_scope(self.evaluation.environment),
                eval_environment_tool_catalog_scope(self.evaluation.environment),
            ):
                authenticated_request = await init_authenticated_request(
                    current_user=self.current_user,
                    credentials=self.credentials,
                    agent_id=self.id,
                    timings_ms=self.preflight_timings_ms,
                )
            self.stamp_preflight("auth_and_agent", step_at)
        # Unscoped callers retain dedup-first admission before dependency loads.
        # ``message_id`` is always client-supplied, so even a first message (no
        # continuation token) is deduped: continuations key on their real
        # conversation id, first messages key on the new-thread namespace per
        # tenant. Without this a retried first message would skip the lock and
        # create a second conversation + double-bill.
        self.requested_conversation_id, self.message_id = extract_client_continuation_ids(self.request)
        self.request_lock_ttl_sec = (
            DEFAULT_SSE_CONNECTION_TIMEOUT if self.request.stream else NON_STREAM_REQUEST_LOCK_TTL_SEC
        )
        step_at = time.perf_counter()
        self.lifecycle = await _acquire_request_lock_and_slot(
            current_user=self.current_user,
            stream=self.request.stream,
            lock_conversation_id=_chat_request_lock_conversation_id(
                self.requested_conversation_id,
                user_id=self.current_user.user_id,
                agent_id=self.id,
            ),
            lock_message_id=self.message_id,
            lock_ttl_sec=self.request_lock_ttl_sec,
            duplicate_detail=(
                "Duplicate request: a previous chat submission with this "
                "message_id is still processing. Wait for it to complete or "
                "fetch the conversation state via "
                "GET /api/v1/conversations/{conversation_id}/stream."
            ),
            duplicate_error_code=ERROR_CODE_DUPLICATE_IN_FLIGHT,
        )
        self.stamp_preflight("request_lock", step_at)
        if authenticated_request is None:
            step_at = time.perf_counter()
            with (
                eval_environment_scope(self.evaluation.environment),
                eval_environment_tool_catalog_scope(self.evaluation.environment),
            ):
                authenticated_request = await init_authenticated_request(
                    current_user=self.current_user,
                    credentials=self.credentials,
                    agent_id=self.id,
                    timings_ms=self.preflight_timings_ms,
                )
            self.stamp_preflight("auth_and_agent", step_at)
        self.user_settings, self.agent = authenticated_request
        require_agent_lab_credentials(self.request, self.agent, self.credentials)
        self.user_settings = merge_runtime_effective_settings(self.user_settings, self.current_user)
        self.user_settings = _isolate_evaluation_settings(
            self.request,
            self.user_settings,
            is_evaluation=self.evaluation.experiment_id is not None or self.evaluation.environment is not None,
        )
        self.requested_kb_ids = self.request.knowledge_bases
        apply_runtime_effective_resources_to_request(self.request, self.current_user)

    async def _start_setup(self) -> None:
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
        self.agent_db_id = _apply_chat_request_context(
            request=self.request,
            user_settings=self.user_settings,
            agent=self.agent,
            request_agent_id=self.id,
        )

        self.allowed_kb_ids_task = asyncio.create_task(
            resolve_requested_agent_knowledge_base_scope(
                agent_db_id=self.agent._db_agent_id,
                agent_name=self.agent.name,
                requested_kb_ids=self.requested_kb_ids,
                current_user=self.current_user,
                http_request=self.http_request,
            )
        )
        self.artifact_types_task = asyncio.create_task(
            prime_tenant_artifact_types_best_effort(self.current_user.tenant_name)
        )
        self.chat_setup_tasks = [self.allowed_kb_ids_task, self.artifact_types_task]

        self.allowed_kb_ids: list[str] | None = None
        if self.requested_kb_ids:
            # Non-empty KB selections can fail authorization; preserve the
            # contract that denied KBs reject before conversation access or
            # creation. Omitted/empty selections continue to overlap with
            # conversation resolution and are awaited before execution.
            step_at = time.perf_counter()
            self.allowed_kb_ids = await self.allowed_kb_ids_task
            await bind_knowledge_base_scope_authority(self.http_request, self.current_user)
            self.stamp_preflight("kb_scope_wait", step_at)
            set_knowledge_bases(self.allowed_kb_ids)

    async def _resolve_conversation(self):
        # Prime per-tenant artifact-type cache so streaming middleware
        # buffers tenant-created XML tags. It is independent of conversation
        # resolution and prompt-context assembly, so it runs in parallel and
        # is awaited before the agent stream can be consumed.

        conversation_owner_user_id = _conversation_owner_for_turn(
            self.request,
            current_user=self.current_user,
            experiment_id=self.evaluation.experiment_id,
            private_evaluation=self.evaluation.private_draft_id is not None,
        )
        (
            conv_metadata,
            self.origin_type,
            origin_id,
            self.origin_metadata,
            self.access_grants,
            self.context_refs,
        ) = _conversation_creation_payload_from_request(
            self.request,
            default_origin_type="user_chat",
            default_surface="playground",
            origin_override=_chat_experiment_origin_override(
                self.evaluation.experiment_id,
                self.evaluation.environment,
                skill_preview_draft_id=self.evaluation.private_draft_id,
                skill_preview_draft_conversation_id=self.evaluation.private_draft_conversation_id,
            ),
        )
        self.tool_preflight = _ToolPreflightState(
            memory_enabled=self.user_settings["capabilities"]["memoryEnabled"],
            chat_search_enabled=self.user_settings["capabilities"]["chatSearchEnabled"],
        )
        # A fresh thread cannot have a goal, so reject invalid tool controls before creating it.
        # Continuations wait for the serialized goal snapshot below.
        if (
            self.requested_conversation_id is None
            and origin_id is None
            and _request_needs_tool_validation(self.request)
        ):
            step_at = time.perf_counter()
            await _prepare_tool_preflight(
                None,
                state=self.tool_preflight,
                tool_catalog=self.agent,
                request=self.request,
                current_user=self.current_user,
                surface="chat",
            )
            self.stamp_preflight("tool_preflight", step_at)

        step_at = time.perf_counter()
        resolve_result, self.origin_sync_pending = await agent_start_service._resolve_chat_conversation(
            requested_conversation_id=self.requested_conversation_id,
            current_user=self.current_user,
            owner_user_id=conversation_owner_user_id,
            agent=self.agent,
            agent_db_id=self.agent_db_id,
            request=self.request,
            conv_metadata=conv_metadata,
            origin_type=self.origin_type,
            origin_id=origin_id,
            origin_metadata=self.origin_metadata,
            access_grants=self.access_grants,
            context_refs=self.context_refs,
            allow_root_agent_switch=self.allow_root_agent_switch,
            tool_preflight=self.tool_preflight,
            experiment_id=self.evaluation.experiment_id,
        )
        self.stamp_preflight("resolve_conversation", step_at)
        self.is_new_conversation = resolve_result.was_created
        self.conversation = resolve_result.conversation
        _require_experiment_conversation_origin(
            self.conversation,
            experiment_id=self.evaluation.experiment_id,
            skill_preview_draft_id=self.evaluation.private_draft_id,
        )
        await require_agent_lab_dispatch(
            self.conversation, self.submitted_request, agent_id=self.agent_db_id, kind="agent"
        )
        self.conversation_id = self.conversation.id
        self.previous_agent_id = self.conversation.agent_id
        self.root_agent_switch_requested = (
            not self.is_new_conversation and self.allow_root_agent_switch and self.previous_agent_id != self.agent_db_id
        )
        # Phase-trace rows are opt-in: only when the request explicitly asks for them.
        self.persist_trace_phases = self.request.debug
        tag_span("conversation_id", self.conversation_id)
        if self.request.retry_failed_turn:
            # Retry compares the explicit input and principal, and carries the original receipt forward.
            self.accepted_request = {"request": self.accepted_request, "principal_id": self.current_user.user_id}
        else:
            self.accepted_request = accepted_execution_request(
                self.accepted_request,
                self.agent,
                self.user_settings,
                self.current_user.user_id,
                request_fields_set=self.submitted_request.model_fields_set,
            )
        return await _replay_or_serialize_chat_turn(
            delivery=self.delivery,
            request=self.request,
            current_user=self.current_user,
            lifecycle=self.lifecycle,
            conversation_id=self.conversation_id,
            message_id=self.message_id,
            is_new_conversation=self.is_new_conversation,
            root_agent_switch_requested=self.root_agent_switch_requested,
            origin_id=origin_id,
            request_lock_ttl_sec=self.request_lock_ttl_sec,
            chat_setup_tasks=self.chat_setup_tasks,
            accepted_request=self.accepted_request,
            agent_db_id=self.agent_db_id,
            stamp_preflight=self.stamp_preflight,
        )

    async def _complete_preflight(self) -> None:
        # Only tool-control requests need goal visibility before stream acceptance.
        # Ordinary turns keep the goal read on the detached preparation path.
        step_at = time.perf_counter()
        await complete_tool_preflight_and_origin_sync(
            self.conversation,
            state=self.tool_preflight,
            tool_catalog=self.agent,
            request=self.request,
            current_user=self.current_user,
            surface="chat",
            origin_sync_pending=self.origin_sync_pending,
            access_grants=self.access_grants,
            context_refs=self.context_refs,
            managed_access_grant_sources=_managed_access_grant_sources_for_request(self.request),
        )
        self.stamp_preflight("tool_preflight_sync", step_at)

        if not self.requested_kb_ids:
            await bind_knowledge_base_scope_authority(self.http_request, self.current_user)
            if not self.request.stream:
                self.allowed_kb_ids = await self.allowed_kb_ids_task
                if self.allowed_kb_ids is not None:
                    set_knowledge_bases(self.allowed_kb_ids)

        validate_applied_chat_configuration_changes(
            request=self.request,
            previous_agent_id=self.previous_agent_id,
            target_agent_id=self.agent_db_id,
            root_agent_switch_requested=self.root_agent_switch_requested,
        )

        # Retarget only after validation. Timeline notices are saved with the
        # prepared user message below, after any regeneration replacement.
        if not self.is_new_conversation and self.allow_root_agent_switch:
            self.conversation = await _switch_conversation_agent_for_turn(
                self.conversation,
                agent_id=self.agent_db_id,
                agent_name=self.agent.name,
            )
            if self.root_agent_switch_requested:
                # A switch is an explicit execution-boundary change. Rebuild
                # this worker's target-agent prompt snapshot so stale-while-
                # revalidate entries from an earlier turn cannot hide current
                # artifacts, skills, KBs, memory, or prompt configuration.
                prompt_block_registry.invalidate_agent_cache(
                    tenant_id=self.current_user.tenant_name,
                    agent_name=self.agent.name,
                )

        _reject_response_variants_without_stream(self.request)
        await _settle_regenerated_turn(
            self.request,
            conversation_id=self.conversation_id,
            is_new_conversation=self.is_new_conversation,
            current_user=self.current_user,
        )

    def _stream_callbacks(self, relay: _DetachedSseRelay):
        async def _publish_preparation_progress(phase: str, status: str) -> None:
            await relay.publish(
                stream_progress_event(
                    conversation_id=self.conversation_id,
                    root_call_id=self.runtime_call_id,
                    parent_call_id=None,
                    phase=f"prep_{phase}",
                    status=status,
                )
            )

        async def _publish_wait_status() -> None:
            await relay.publish(
                stream_progress_event(
                    conversation_id=self.conversation_id,
                    root_call_id=self.runtime_call_id,
                    phase=_ROOT_TURN_WAIT_STATUS_PHASE,
                    status=_ROOT_TURN_WAIT_STATUS,
                )
            )

        async def _prepare_turn(
            turn_conversation: ConversationData, admitted_input: AdmittedChatInput
        ) -> ChatRunPreparation:
            background_allowed_kb_ids = self.allowed_kb_ids
            if not self.requested_kb_ids:
                background_allowed_kb_ids = await self.allowed_kb_ids_task
                if background_allowed_kb_ids is not None:
                    set_knowledge_bases(background_allowed_kb_ids)
            return await prepare_agent_chat_run(
                request=self.request,
                current_user=self.current_user,
                agent=self.agent,
                request_agent_id=self.id,
                agent_db_id=self.agent_db_id,
                user_settings=self.user_settings,
                allowed_kb_ids=background_allowed_kb_ids,
                conversation=turn_conversation,
                conversation_id=self.conversation_id,
                prepared_active_goal=self.tool_preflight.prepared_active_goal,
                message_id=self.message_id,
                is_new_conversation=self.is_new_conversation,
                origin_type=self.origin_type,
                origin_metadata=self.origin_metadata,
                root_call_id=self.runtime_call_id,
                preparation_progress_callback=_publish_preparation_progress,
                preflight_started_at=self.preflight_started_at,
                preflight_timings_ms=self.preflight_timings_ms,
                eval_environment=self.evaluation.environment,
                eval_tool_mocks=self.evaluation.tool_mocks,
                eval_tool_effects_mode=self.evaluation.tool_effects_mode,
                isolated_evaluation=self.evaluation.private_draft_id is not None,
                admitted_input=admitted_input,
            )

        async def _publish_run_accepted(run_id: str) -> None:
            await relay.publish(
                stream_run_started_event(
                    conversation_id=self.conversation_id,
                    root_call_id=self.runtime_call_id,
                    conversation_run_id=run_id,
                )
            )

        return _publish_wait_status, _prepare_turn, _publish_run_accepted

    async def _build_stream(self, prepared_run, turn_token):
        _schedule_auto_title_if_needed(
            prepared_run,
            conversation=self.conversation,
            user_settings=self.user_settings,
            is_regeneration=self.request.regenerate_after_user_part_id is not None or self.request.retry_failed_turn,
        )
        kwargs = build_runtime_kwargs(
            self.request,
            user_id=self.current_user.user_id,
            show_reasoning=self.user_settings["general"]["showReasoning"],
            include_llm_overrides=True,
        )
        # Reserve variant slots before guardrails so the prompt
        # verdict can reach every variant's assistant seq, not just
        # the one that inherits the turn's root_call_id.
        compare_slots = (
            None
            if self.request.response_variants is None
            else await allocate_compare_variant_slots(
                response_variants=self.request.response_variants,
                turn_root_call_id=self.runtime_call_id,
                conversation_id=self.conversation_id,
                base_initial_seq=prepared_run.initial_seq,
                base_seq_block_end=prepared_run.seq_block_end,
                base_request_context=prepared_run.request_context,
                resources=self.resources,
            )
        )
        guardrail_execution_plan = await prepare_prompt_guardrails(
            tenant=self.current_user.tenant_name,
            user_id=self.current_user.user_id,
            agent_id=self.agent._db_agent_id,
            conversation_id=self.conversation_id,
            message_id=self.message_id,
            root_call_id=self.runtime_call_id,
            run_id=self.conversation_run_id,
            user_text=self.request.message,
            target_user_seq=prepared_run.user_seq,
            target_assistant_seq=prepared_run.initial_seq,
            model_policy_overlay=runtime_model_policy_overlay(self.current_user),
            variant_targets=(() if compare_slots is None else compare_variant_guardrail_targets(compare_slots)),
            eval_guardrails_enabled=self.evaluation.effective_guardrails,
        )
        dispatch_ms = _record_agent_run_dispatch_latency(
            prepared_run.request_context,
            request_started_at=self.request_started_at,
        )
        logger.info(
            f"[Latency] chat request_to_agent_run_ms={dispatch_ms:.1f} "
            f"conversation_id={self.conversation_id} root_call_id={self.runtime_call_id}"
        )

        _build_variant_run = functools.partial(
            build_chat_variant_run,
            agent=self.agent,
            request=self.request,
            prepared_run=prepared_run,
            conversation_id=self.conversation_id,
            message_id=self.message_id,
            persist_trace_phases=self.persist_trace_phases,
            request_started_at=self.request_started_at,
            guardrail_execution_plan=guardrail_execution_plan,
            conversation_run_id=self.conversation_run_id,
        )

        event_generator = build_turn_event_generator(
            slots=compare_slots,
            turn_root_call_id=self.runtime_call_id,
            base_initial_seq=prepared_run.initial_seq,
            base_seq_block_end=prepared_run.seq_block_end,
            base_request_context=prepared_run.request_context,
            base_kwargs=kwargs,
            agent_default_model=self.agent.config.llm_config.get("model"),
            build_run=_build_variant_run,
            turn_cancellation_token=turn_token,
        )
        return event_generator

    async def _run_stream_after_accepted(self, relay: _DetachedSseRelay) -> None:
        turn_state = _ChatTurnState()
        consume_started = False
        self.resources = contextlib.AsyncExitStack()

        _publish_wait_status, _prepare_turn, _publish_run_accepted = self._stream_callbacks(relay)
        try:
            await ensure_runtime_call_id_available(self.runtime_call_id)
            prepared_run, turn_lease, turn_token = await _admit_and_prepare_chat_turn(
                state=turn_state,
                resources=self.resources,
                lifecycle=self.lifecycle,
                request=self.request,
                current_user=self.current_user,
                agent=self.agent,
                agent_db_id=self.agent_db_id,
                conversation=self.conversation,
                is_new_conversation=self.is_new_conversation,
                message_id=self.message_id,
                root_call_id=self.runtime_call_id,
                origin_type=self.origin_type,
                eval_environment=self.evaluation.environment,
                accepted_request=self.accepted_request,
                prepare=_prepare_turn,
                on_wait=_publish_wait_status,
                on_accepted=_publish_run_accepted,
            )
            self.conversation_run_id = turn_state.run_id
            budget_warning_preflight = await capture_preflight(self.current_user)
            await persist_applied_chat_configuration_changes_best_effort(
                request=self.request,
                conversation_id=self.conversation_id,
                message_id=self.message_id,
                target_agent=self.agent,
                persist_root_agent=self.is_new_conversation or self.root_agent_switch_requested,
                persist_model=True,
                regenerated_root_agent_event=prepared_run.regenerated_root_agent_event,
            )
            await self.artifact_types_task
            prepared_run.request_context.structured_preview = self.request.structured_preview
            prepared_run.request_context.tool_approval_policies = self.tool_preflight.approval_policy_context
            prepared_run.request_context.owner_pre_authorized_tools = _bind_tool_pre_authorizations(
                self.request, self.current_user
            )
            event_generator = await self._build_stream(prepared_run, turn_token)
            consume_started = True
            await consume_detached_chat_stream(
                event_generator=_serialized_chat_run(
                    conversation_id=self.conversation_id,
                    event_generator=event_generator,
                    turn_lease=turn_lease,
                    request_context=prepared_run.request_context,
                ),
                relay=relay,
                conversation_id=self.conversation_id,
                user_id=self.current_user.user_id,
                tenant_name=self.current_user.tenant_name,
                agent_id=self.agent._db_agent_id,
                root_call_id=self.runtime_call_id,
                lock_lease=self.background_lock_lease,
                conversation_run_id=self.conversation_run_id,
                schedule_memory=prepared_run.schedule_memory,
                budget_warning_preflight=budget_warning_preflight,
            )
        except BaseException as exc:
            if consume_started:
                raise
            # Preflight failed before (or while) the run row was created;
            # free the conversation-turn lock so the retry isn't blocked.
            await self.lifecycle.release_conversation_turn_lock()
            await _cancel_and_drain_tasks(self.chat_setup_tasks)
            if isinstance(exc, (asyncio.CancelledError, OperationCancelled)):
                cleanup = asyncio.create_task(
                    _cancel_preflight_detached_stream(
                        relay=relay,
                        root_call_id=self.runtime_call_id,
                        lock_lease=self.background_lock_lease,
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
                    conversation_id=self.conversation_id,
                    message_id=self.message_id,
                    root_call_id=self.runtime_call_id,
                    user_id=self.current_user.user_id,
                    lock_lease=self.background_lock_lease,
                )
                if recovered:
                    return
            await _fail_preflight_detached_stream(
                relay=relay,
                conversation_id=self.conversation_id,
                root_call_id=self.runtime_call_id,
                lock_lease=self.background_lock_lease,
                conversation_run_id=turn_state.run_id,
                user_message_persisted=turn_state.input_persisted,
                exc=exc,
            )
        finally:
            # The consumer or the failure path above settled the run; release its turn.
            await self.resources.aclose()

    async def _start_stream(self):
        self.runtime_call_id = build_call_id("agent")
        self.lifecycle.runtime_call_id = self.runtime_call_id
        self.background_lock_lease = self.lifecycle.lock_lease

        response = await start_detached_agent_events(
            delivery=self.delivery,
            tenant_name=self.current_user.tenant_name,
            conversation_id=self.conversation_id,
            root_call_id=self.runtime_call_id,
            accepted_event=stream_accepted_event(
                conversation_id=self.conversation_id,
                message_id=self.message_id,
                root_call_id=self.runtime_call_id,
                conversation_run_id=None,
            ),
            run_detached=self._run_stream_after_accepted,
            description=f"detached chat execution {self.conversation_id}",
            include_trace_phases=self.request.debug,
            sse_lease=self.lifecycle.take_sse_lease(),
        )
        self.lifecycle.hand_off()
        return response

    async def _execute_non_stream(self, prepared_run, turn_lease, turn_token, turn_state, budget_warning_preflight):
        await self.artifact_types_task
        prepared_run.request_context.tool_approval_policies = self.tool_preflight.approval_policy_context
        prepared_run.request_context.owner_pre_authorized_tools = _bind_tool_pre_authorizations(
            self.request, self.current_user
        )

        kwargs = build_runtime_kwargs(
            self.request,
            user_id=self.current_user.user_id,
            show_reasoning=self.user_settings["general"]["showReasoning"],
            include_llm_overrides=True,
        )
        guardrail_execution_plan = await prepare_prompt_guardrails(
            tenant=self.current_user.tenant_name,
            user_id=self.current_user.user_id,
            agent_id=self.agent._db_agent_id,
            conversation_id=self.conversation_id,
            message_id=self.message_id,
            root_call_id=self.lifecycle.runtime_call_id,
            run_id=self.lifecycle.run_id,
            user_text=self.request.message,
            target_user_seq=prepared_run.user_seq,
            target_assistant_seq=prepared_run.initial_seq,
            model_policy_overlay=runtime_model_policy_overlay(self.current_user),
            eval_guardrails_enabled=self.evaluation.effective_guardrails,
        )
        dispatch_ms = _record_agent_run_dispatch_latency(
            prepared_run.request_context,
            request_started_at=self.request_started_at,
        )
        logger.info(
            f"[Latency] chat request_to_agent_run_ms={dispatch_ms:.1f} "
            f"conversation_id={self.conversation_id} root_call_id={self.lifecycle.runtime_call_id}"
        )
        event_generator = self.agent.run(
            input=prepared_run.agent_input,
            stream=False,
            verbose=self.request.verbose,
            call_id=self.lifecycle.runtime_call_id,
            cancellation_token=turn_token,
            conversation_id=self.conversation_id,
            request_started_at=self.request_started_at,
            # Pass the persisted user message part ID so downstream tools can
            # attribute artifact writes/updates to the originating request.
            message_id=self.message_id,
            conversation_history=prepared_run.conversation_history,
            request_context=prepared_run.request_context,
            initial_seq=prepared_run.initial_seq,
            seq_block_end=prepared_run.seq_block_end,
            user_turn_started_at=prepared_run.user_turn_started_at,
            persist_trace_phases=self.persist_trace_phases,
            history_preloaded=True,
            guardrail_execution_plan=guardrail_execution_plan,
            prompt_background_job_scheduled=True,
            guardrail_run_id=self.lifecycle.run_id,
            guardrail_user_prompt=self.request.message,
            **kwargs,
        )

        _schedule_auto_title_if_needed(
            prepared_run,
            conversation=self.conversation,
            user_settings=self.user_settings,
            is_regeneration=self.request.regenerate_after_user_part_id is not None or self.request.retry_failed_turn,
        )

        async def _build_chat_response(
            events: list[Any], final_status: str, error_info: dict[str, Any] | None
        ) -> dict[str, Any]:
            return await _chat_response_payload(
                events=events,
                conversation_id=self.conversation_id,
                message_id=self.message_id,
                root_call_id=self.lifecycle.runtime_call_id,
                run_status=final_status,
                error_info=error_info,
                origin_metadata=self.origin_metadata,
                budget_warning_preflight=budget_warning_preflight,
                tenant_id=self.current_user.tenant_name,
                user_id=self.current_user.user_id,
            )

        async def _build_in_progress_response() -> dict[str, Any]:
            response = await existing_chat_response_payload(
                self.conversation_id,
                self.message_id,
                user_id=self.current_user.user_id,
            )
            if response is None:
                raise RuntimeError(
                    f"Accepted chat turn is missing its persisted response "
                    f"(conversation_id={self.conversation_id}, message_id={self.message_id})"
                )
            return response

        async def _cancel_experiment_run() -> None:
            await cancel_active_runs_for_conversation(
                self.conversation_id,
                tenant=self.current_user.tenant_name,
                user_id=self.current_user.user_id,
                origin_type=EXPERIMENT_ORIGIN_TYPE,
            )

        return await execute_prepared_run(
            delivery=self.delivery,
            lifecycle=self.lifecycle,
            conversation_id=self.conversation_id,
            message_id=self.message_id,
            user_id=self.current_user.user_id,
            tenant_name=self.current_user.tenant_name,
            agent_id=self.agent._db_agent_id,
            stream=False,
            surface="chat",
            event_generator=_serialized_chat_run(
                conversation_id=self.conversation_id,
                event_generator=event_generator,
                turn_lease=turn_lease,
                request_context=prepared_run.request_context,
            ),
            schedule_memory=prepared_run.schedule_memory,
            persist_error_on_failure=True,
            build_non_stream_response=_build_chat_response,
            detached_description=f"detached chat execution {self.conversation_id}",
            build_in_progress_response=(
                _build_in_progress_response if prepared_run.request_context.automated else None
            ),
            build_accepted_response=_accepted_chat_response_builder(
                registered=turn_state.completion_callback_registered,
                conversation_id=self.conversation_id,
                run_id=self.lifecycle.run_id,
            ),
            include_trace_phases=self.request.debug,
            cancel_on_request_cancel=_cancel_experiment_run if self.evaluation.experiment_id is not None else None,
        )

    async def _run_non_stream(self):
        self.lifecycle.runtime_call_id = build_call_id("agent")
        await ensure_runtime_call_id_available(self.lifecycle.runtime_call_id)
        self.lifecycle.execution_resources = contextlib.AsyncExitStack()
        turn_state = _ChatTurnState()

        async def _prepare_turn(
            turn_conversation: ConversationData, admitted_input: AdmittedChatInput
        ) -> ChatRunPreparation:
            return await prepare_agent_chat_run(
                request=self.request,
                current_user=self.current_user,
                agent=self.agent,
                request_agent_id=self.id,
                agent_db_id=self.agent_db_id,
                user_settings=self.user_settings,
                allowed_kb_ids=self.allowed_kb_ids,
                conversation=turn_conversation,
                conversation_id=self.conversation_id,
                prepared_active_goal=self.tool_preflight.prepared_active_goal,
                message_id=self.message_id,
                is_new_conversation=self.is_new_conversation,
                origin_type=self.origin_type,
                origin_metadata=self.origin_metadata,
                root_call_id=self.lifecycle.runtime_call_id,
                preflight_started_at=self.preflight_started_at,
                preflight_timings_ms=self.preflight_timings_ms,
                eval_environment=self.evaluation.environment,
                eval_tool_mocks=self.evaluation.tool_mocks,
                eval_tool_effects_mode=self.evaluation.tool_effects_mode,
                isolated_evaluation=self.evaluation.private_draft_id is not None,
                admitted_input=admitted_input,
            )

        try:
            prepared_run, turn_lease, turn_token = await _admit_and_prepare_chat_turn(
                state=turn_state,
                resources=self.lifecycle.execution_resources,
                lifecycle=self.lifecycle,
                request=self.request,
                current_user=self.current_user,
                agent=self.agent,
                agent_db_id=self.agent_db_id,
                conversation=self.conversation,
                is_new_conversation=self.is_new_conversation,
                message_id=self.message_id,
                root_call_id=self.lifecycle.runtime_call_id,
                origin_type=self.origin_type,
                eval_environment=self.evaluation.environment,
                accepted_request=self.accepted_request,
                prepare=_prepare_turn,
            )
            budget_warning_preflight = await capture_preflight(self.current_user)
            await persist_applied_chat_configuration_changes_best_effort(
                request=self.request,
                conversation_id=self.conversation_id,
                message_id=self.message_id,
                target_agent=self.agent,
                persist_root_agent=self.is_new_conversation or self.root_agent_switch_requested,
                persist_model=True,
                regenerated_root_agent_event=prepared_run.regenerated_root_agent_event,
            )
        except HTTPException as exc:
            replay_duplicate = (
                not self.request.regenerate_after_user_part_id
                and not self.root_agent_switch_requested
                and _is_duplicate_user_message_error(exc)
            )
            existing_response = (
                await existing_chat_response_payload(
                    self.conversation_id,
                    self.message_id,
                    user_id=self.current_user.user_id,
                )
                if replay_duplicate
                else None
            )
            if existing_response is None:
                raise
            await self.lifecycle.fail(status="failed", error_info=_error_info(exc, self.lifecycle.runtime_call_id))
            await self.lifecycle.release_lock_if_unhanded()
            await _cancel_and_drain_tasks(self.chat_setup_tasks)
            response = await _existing_chat_turn_lifecycle_response(
                delivery=self.delivery,
                lifecycle=self.lifecycle,
                existing_response=existing_response,
                stream=self.request.stream,
            )
            self.lifecycle.hand_off()
            return response
        finally:
            if turn_state.input_persisted:
                self._persisted_conversation_id = self.conversation_id
        return await self._execute_non_stream(
            prepared_run, turn_lease, turn_token, turn_state, budget_warning_preflight
        )
