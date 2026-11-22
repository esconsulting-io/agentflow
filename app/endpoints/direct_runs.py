"""Direct tool and sub-agent execution endpoints."""

import asyncio
from collections.abc import AsyncIterator
import contextlib
from datetime import datetime
from typing import Any
import uuid

from fastapi import Depends, Header, HTTPException, Path, Request, Security
from fastapi.security import HTTPAuthorizationCredentials
from sqlalchemy.exc import IntegrityError

from app.api_errors import ApiError
from app.endpoints.chat_preparation import (
    _prepare_agent_chat_run,
    _resolve_automated_turn,
    admit_agent_chat_input,
)
from app.endpoints.execution import (
    _ROOT_TURN_BUSY_RETRY_AFTER_SECONDS,
    _acquire_request_lock_and_slot,
    _apply_agent_defaults,
    _build_runtime_kwargs,
    _complete_tool_preflight_and_origin_sync,
    _conversation_creation_payload_from_request,
    _ensure_runtime_call_id_available,
    _error_info,
    _execute_prepared_run,
    _ExecutionLifecycle,
    _existing_chat_turn_response,
    _fail_unhanded_chat_turn,
    _guard_conversation_turn_serialization,
    _http_exception_message,
    _init_authenticated_request,
    _is_duplicate_user_message_error,
    _managed_access_grant_sources_for_request,
    _prepare_tool_preflight,
    _register_owned_chat_root,
    _reload_chat_conversation_for_turn,
    _request_needs_conversation_turn_serialization,
    _request_needs_tool_validation,
    _resolve_or_create_conversation,
    _resolve_origin_conversation_before_sync,
    _serialized_chat_run,
    _settle_regenerated_turn,
    _stage_existing_origin_sync,
    _tool_preflight_before_conversation_create,
    _ToolPreflightState,
    router,
)
from app.endpoints.execution_principal import get_execution_principal
from app.endpoints.knowledge_base_scope import resolve_requested_agent_knowledge_base_scope
from app.endpoints.principal_guards import (
    MACHINE_AGENT_CHAT_SCOPE,
    require_user_or_scoped_machine_principal,
)
from app.endpoints.request_context import set_request_tool_context as _set_request_tool_context
from app.endpoints.shared import (
    AGENTFLOW_ERROR_CODE_HEADER,
    ERROR_CODE_DUPLICATE_IN_FLIGHT,
    ERROR_CODE_ROOT_TURN_BUSY,
    SubAgentCallRequest,
    ToolCallRequest,
    _existing_chat_response_payload,
    _resolve_agent_db_id,
    conflict_error,
    get_agent_by_id,
    logger,
    require_sub_agent,
)
from app.middleware.auth0_middleware import (
    AuthenticatedPrincipal,
    get_current_principal,
    security,
)
from framework.cancellation import OperationCancelled
from framework.context.tool_context import (
    get_knowledge_base_scope,
    set_agent_id,
    set_agent_name,
    set_artifacts,
    set_knowledge_bases,
    set_memory_policy,
    set_skills,
)
from framework.database._sqlstate import PG_UNIQUE_VIOLATION, constraint_name, sqlstate
from framework.database.connection import get_database
from framework.execution.request_lock import RequestLockUnavailable
from framework.execution.request_preparation import load_run_memory_enabled
from framework.execution.root_turn import RootTurnBusy, hold_root_turn
from framework.execution.runtime_context import RuntimeContext
from framework.execution.scoped_runtime import (
    apply_runtime_effective_resources_to_request,
    executable_is_enabled_by_runtime_decisions,
    merge_runtime_effective_settings,
    resource_is_enabled_by_runtime_decisions,
    runtime_model_policy_overlay,
    runtime_resource_decisions,
)
from framework.guardrails.prompt_block import prepare_prompt_guardrails
from framework.models.enums import ExecutionType
from framework.models.executable import Event, EventType
from framework.models.memory_policy import MEMORY_TOOL_NAMES, MemoryPolicy, effective_memory_policy
from framework.observability.request_debug import request_debug_capture
from framework.observability.tracing import tag_span
from framework.services import agent_chat_runtime
from framework.services.agent_relationship_authority_service import (
    InactiveSubAgentRelationshipError,
    require_active_sub_agent_relationships,
)
from framework.services.agent_tool_assignment_service import (
    AgentToolAuthorityError,
    require_active_agent_tools,
)
from framework.services.client_request_cancellation import begin_client_request_execution
from framework.services.conversation_root_turn_service import RootTurnLease, bind_root_turn
from framework.services.conversation_service import ConversationService
from framework.services.execution_contract import (
    TERMINAL_OUTCOME_USER_STOPPED,
    build_execution_part_id,
    terminal_outcome_from_metadata,
)
from framework.services.execution_guard import execution_guard, execution_start_guard
from framework.services.execution_service import ExecutionService
from framework.services.outbox_handlers import HANDLER_COMPLETE_EXECUTION_PART
from framework.services.outbox_service import enqueue_outbox
from framework.services.prompt_config_service import PromptConfigReadTimeout
from framework.streaming.artifact_parsers import prime_tenant_artifact_types_best_effort
from framework.streaming.response import DEFAULT_SSE_CONNECTION_TIMEOUT
from framework.tools.argument_locks import FILLED_ARGUMENTS_KEY, framework_filled_arguments
from framework.tools.auth import require_tool_runtime_policy
from framework.tools.runtime_context import build_tool_runtime_context
from framework.utils.datetime_utils import utc_now_naive
from framework.utils.kwargs_utils import build_call_id, extract_client_continuation_ids
from framework.utils.serialization import safe_json_serialize


def _direct_tool_idempotency_key(request: ToolCallRequest, idempotency_key_header: str | None) -> str | None:
    if request.idempotency_key is not None:
        return request.idempotency_key
    if idempotency_key_header is None:
        return None
    if not idempotency_key_header:
        raise HTTPException(status_code=422, detail="Idempotency-Key must be a non-empty string")
    if idempotency_key_header != idempotency_key_header.strip():
        raise HTTPException(status_code=422, detail="Idempotency-Key cannot include leading or trailing whitespace")
    return idempotency_key_header


def _reject_direct_tool_non_blocking(request: ToolCallRequest) -> None:
    """Direct tool execution is synchronous; background dispatch belongs to agent tool calls."""
    if "blocking" in request.arguments and request.arguments["blocking"] is not True:
        raise HTTPException(
            status_code=400,
            detail="Direct tool execution only supports blocking=true; omit blocking or set it to true.",
        )


def _direct_tool_runtime_context(
    request: ToolCallRequest,
    *,
    origin_type: str,
    memory_enabled: bool,
    memory_policy: MemoryPolicy,
) -> RuntimeContext:
    return RuntimeContext(
        memory_enabled=memory_enabled,
        memory_policy=memory_policy,
        knowledge_base_scope=get_knowledge_base_scope(),
        tool_approval_policies=_direct_tool_approval_policy_context(request.tool_approval_policies),
        automated=_resolve_automated_turn(request, origin_type),
        origin_type=origin_type,
    )


def _direct_tool_approval_policy_context(policy: Any) -> str | dict[str, list[str]] | None:
    if policy is None or isinstance(policy, str):
        return policy
    context: dict[str, list[str]] = {}
    if getattr(policy, "always", None) is not None:
        context["always"] = list(policy.always.tool_names)
    if getattr(policy, "never", None) is not None:
        context["never"] = list(policy.never.tool_names)
    return context


def _execution_output_data(result: Any) -> dict[str, Any] | None:
    serialized = safe_json_serialize(result)
    if isinstance(serialized, dict):
        return serialized
    if isinstance(serialized, str):
        return {"result": serialized, "type": "string"}
    if serialized is None:
        return None
    return {"result": serialized, "type": type(serialized).__name__}


async def _complete_direct_tool_execution_part(
    *,
    conversation_id: str,
    call_id: str,
    result: Any,
    error_info: dict[str, Any] | None,
    status: str,
    completed_at: datetime,
    extra_metadata: dict[str, Any] | None = None,
) -> None:
    output_data = _execution_output_data(result)
    if status == "cancelled":
        if output_data is None:
            output_data = {"cancelled": True}
        else:
            output_data["cancelled"] = True

    try:
        # No ``seq`` in the payload: ``complete_execution_part_atomic``
        # reserves the response seq at apply time, so a live event seq that
        # is stale by the time the outbox applies can never collide with the
        # unique conversation-seq index and park the row.
        #
        # ``completed_at`` is the caller's instant, not the applier's: the
        # apply is fire-and-forget and a failed one is retried by the outbox
        # worker on exponential backoff, so letting the handler stamp its own
        # clock folds that lag into the row's ``duration_ms``.
        payload = {
            "part_id": build_execution_part_id(conversation_id, call_id),
            "output_data": output_data,
            "error_info": error_info if status == "failed" else None,
            "status": status,
            "completed_at": completed_at.isoformat(),
        }
        if extra_metadata is not None:
            payload["extra_metadata"] = extra_metadata
        await enqueue_outbox(HANDLER_COMPLETE_EXECUTION_PART, payload)
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(
            f"Failed to durably complete direct tool execution conversation_id={conversation_id} call_id={call_id}"
        ) from exc


async def _direct_tool_persisting_stream(
    *,
    event_generator: Any,
    conversation_id: str,
    call_id: str,
    execution_part_started: bool,
) -> AsyncIterator[Any]:
    """Forward direct-tool events only after the terminal row is durable."""
    completion_recorded = False
    completion_attempted = False

    async def record_completion(
        *,
        result: Any,
        error_info: dict[str, Any] | None,
        status: str,
        extra_metadata: dict[str, Any] | None = None,
    ) -> None:
        nonlocal completion_attempted, completion_recorded
        if completion_recorded or not execution_part_started:
            return
        # The tool is finished by the time this is reached — the terminal event
        # was just observed, or the stream just raised. Everything from here on
        # is the write, and the write is deferred.
        completed_at = utc_now_naive()
        completion_attempted = True
        await _complete_direct_tool_execution_part(
            conversation_id=conversation_id,
            call_id=call_id,
            result=result,
            error_info=error_info,
            status=status,
            completed_at=completed_at,
            extra_metadata=extra_metadata,
        )
        completion_recorded = True

    try:
        async with contextlib.aclosing(event_generator) as guarded:
            async for event in guarded:
                if isinstance(event, Event) and event.call_id == call_id:
                    if event.type == EventType.END and isinstance(event.content, dict):
                        final_result = event.content.get("result")
                        terminal_outcome, terminal_status = terminal_outcome_from_metadata(
                            event.metadata.additional_data if event.metadata else None
                        )
                        cancelled_info = agent_chat_runtime.root_end_cancelled_info(event, root_call_id=call_id)
                        error_info = (
                            None
                            if cancelled_info or terminal_status in {"cancelled", "completed"}
                            else agent_chat_runtime.error_info_from_end_result(final_result)
                        )
                        await record_completion(
                            result=final_result,
                            error_info=error_info,
                            status=terminal_status
                            or ("cancelled" if cancelled_info else ("failed" if error_info else "completed")),
                            extra_metadata={"terminal_outcome": terminal_outcome} if terminal_outcome else None,
                        )
                    elif event.type == EventType.ERROR:
                        error_info = agent_chat_runtime.error_info_from_event(event)
                        await record_completion(
                            result=event.content,
                            error_info=error_info,
                            status="cancelled" if error_info.get("error_type") == "OperationCancelled" else "failed",
                        )
                yield event
    except (asyncio.CancelledError, GeneratorExit):
        # Guard the completion write so an outbox failure inside
        # ``record_completion`` (which can raise ``RuntimeError`` from
        # ``_complete_direct_tool_execution_part``) doesn't shadow the
        # original cancellation or consumer close. The bare ``raise`` below
        # preserves that signal so downstream cleanup sees the same outcome.
        if not completion_recorded and not completion_attempted:
            try:
                await record_completion(
                    result={
                        "cancelled": True,
                        "status": "cancelled",
                        "terminal_outcome": TERMINAL_OUTCOME_USER_STOPPED,
                    },
                    error_info=None,
                    status="cancelled",
                    extra_metadata={"terminal_outcome": TERMINAL_OUTCOME_USER_STOPPED},
                )
            except Exception as record_exc:  # noqa: BLE001
                logger.warning(f"record_completion failed during cancellation: {record_exc}")
        raise
    except Exception as exc:  # noqa: BLE001
        # Same guard: preserve the original exception's identity even if
        # the completion write fails.
        if not completion_recorded and not completion_attempted:
            try:
                await record_completion(
                    result=None,
                    error_info=_error_info(exc, call_id),
                    status="failed",
                )
            except Exception as record_exc:  # noqa: BLE001
                logger.warning(f"record_completion failed during error handling: {record_exc}")
        raise
    else:
        if not completion_recorded and not completion_attempted:
            await record_completion(result=None, error_info=None, status="completed")


@router.post("/agents/{agent_id}/tools/{tool_id}/run", name="run_tool")
async def run_tool_directly(
    request: ToolCallRequest,
    http_request: Request = None,  # type: ignore[assignment]
    agent_id: str = Path(..., description="The agent ID"),
    tool_id: str = Path(..., description="The tool ID or name"),
    idempotency_key_header: str | None = Header(None, alias="Idempotency-Key"),
    current_user: AuthenticatedPrincipal = Security(
        get_current_principal,
        scopes=[MACHINE_AGENT_CHAT_SCOPE],
    ),
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
):
    """Run a tool directly for a user or an ``agentflow:agent:chat`` machine principal.

    User bearer tokens propagate to user-auth tools. Machine callers retain
    delegated tenant/user context without forwarding their machine bearer token.
    """
    current_user = await get_execution_principal(http_request, current_user)
    lifecycle = _ExecutionLifecycle(tenant_name=current_user.tenant_name)
    try:
        require_user_or_scoped_machine_principal(
            current_user,
            required_scope=MACHINE_AGENT_CHAT_SCOPE,
            detail="Machine token is missing required scope for direct tool execution.",
        )
        await _set_request_tool_context(
            current_user=current_user,
            credentials=credentials,
        )

        agent = await get_agent_by_id(agent_id)
        resource_decisions = runtime_resource_decisions(current_user)
        if not executable_is_enabled_by_runtime_decisions(
            resource_decisions,
            executable=agent,
            resource_name=agent.name,
        ):
            raise HTTPException(status_code=404, detail=f"Agent with ID '{agent_id}' not found")
        tool_owner = agent
        if tool_owner._db_agent_id:
            set_agent_id(tool_owner._db_agent_id)
            set_agent_name(tool_owner.name)

        # Try to look up tool by ID (UUID) first, then by name
        tool = None
        is_uuid = False
        try:
            uuid.UUID(tool_id)
            is_uuid = True
            tool = agent.tool_manager.get_tool_by_id(tool_id)
        except (ValueError, TypeError):
            # Not a valid UUID - try looking up by name
            tool = agent.tool_manager.get_tool(tool_id)

        # If tool not found on main agent, search sub-agents by the same identifier.
        if not tool:
            sub_agent_ids = agent.list_sub_agent_ids()
            sub_agents = await asyncio.gather(
                *(agent.get_sub_agent(sid) for sid in sub_agent_ids),
                return_exceptions=True,
            )
            for sub_agent in sub_agents:
                if isinstance(sub_agent, BaseException):
                    logger.debug(f"Sub-agent load failed during tool lookup: {sub_agent}")
                    continue
                if not sub_agent:
                    continue
                if is_uuid:
                    tool = sub_agent.tool_manager.get_tool_by_id(tool_id)
                else:
                    tool = sub_agent.tool_manager.get_tool(tool_id)
                if tool:
                    tool_owner = sub_agent
                    logger.info(f"Found tool '{tool_id}' on sub-agent '{sub_agent.name}'")
                    break

        if not tool:
            raise HTTPException(status_code=404, detail=f"Tool '{tool_id}' not found")
        if tool_owner is not agent and not resource_is_enabled_by_runtime_decisions(
            resource_decisions,
            resource_type="sub_agent",
            resource_name=tool_owner.name,
            resource_id=str(getattr(tool_owner, "id", None) or tool_owner.name),
        ):
            raise HTTPException(status_code=404, detail=f"Tool '{tool_id}' not found")
        if getattr(tool, "role", None) == ExecutionType.SUB_AGENT:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"'{tool.name}' is a sub-agent. Use "
                    f"/api/v1/agents/{agent_id}/sub-agents/{tool.id}/run for direct sub-agent execution."
                ),
            )
        if not executable_is_enabled_by_runtime_decisions(
            resource_decisions,
            executable=tool,
            resource_name=tool.name,
        ):
            raise HTTPException(status_code=404, detail=f"Tool '{tool_id}' not found")
        from framework.exceptions import ToolExecutionError
        from framework.extensions.tool_runtime_policy import require_tool_runtime_enabled

        try:
            require_tool_runtime_enabled(tool.name)
        except ToolExecutionError as exc:
            raise HTTPException(
                status_code=403,
                detail={"error_type": exc.error_type, "message": exc.message, "retryable": False},
            ) from exc
        _reject_direct_tool_non_blocking(request)
        try:
            require_tool_runtime_policy(
                tool_name=tool.name,
                auth=getattr(tool, "auth", None),
                supports_async=getattr(tool, "supports_async", False),
                blocking=True,
            )
        except (TypeError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        memory_enabled = await load_run_memory_enabled(current_user.user_id, current_user)
        # With memory off the memory tools are hidden, here as in agent runs.
        if not memory_enabled and tool.name in MEMORY_TOOL_NAMES:
            raise HTTPException(status_code=404, detail=f"Tool '{tool_id}' not found")
        memory_policy = effective_memory_policy(
            tool_owner.config.memory_policy,
            None,
            current_user,
            memory_enabled=memory_enabled,
        )
        agent_scope_id = _resolve_agent_db_id(agent, agent_id)
        # Unconditional so a sub-agent owner without ``_db_agent_id``
        # clears the parent's value set above instead of letting it
        # leak into the tool's execution context. Same applies to the
        # name — without the paired clear, a tool routed to a sub-agent
        # would still attribute LLM calls to the parent.
        set_agent_id(tool_owner._db_agent_id)
        set_agent_name(tool_owner.name)
        tool_owner_db_id = _resolve_agent_db_id(tool_owner, agent_id)
        allowed_kb_ids = await resolve_requested_agent_knowledge_base_scope(
            agent_db_id=tool_owner_db_id,
            agent_name=tool_owner.name,
            requested_kb_ids=None,
            current_user=current_user,
            http_request=http_request,
        )
        if allowed_kb_ids is not None:
            set_knowledge_bases(allowed_kb_ids)

        idempotency_key = _direct_tool_idempotency_key(request, idempotency_key_header)
        message_id = request.message_id or idempotency_key or f"msg_{uuid.uuid4().hex}"

        # Idempotency lock first — only client-supplied ``idempotency_key``
        # requests get dedup, and they short-circuit before any DB work to
        # avoid creating a conversation row for a duplicate retry. The lock
        # keys on (agent, tool, idempotency_key) since the actual conversation
        # id is server-generated and not known yet. One-shot direct tool calls
        # (random ``message_id``) skip the lock — there's nothing meaningful
        # to dedup against.
        lock_id = idempotency_key
        lock_conversation_key = f"direct_tool:{agent_id}:{tool_id}"
        lifecycle = await _acquire_request_lock_and_slot(
            current_user=current_user,
            stream=request.stream,
            lock_conversation_id=lock_conversation_key if lock_id else None,
            lock_message_id=lock_id,
            lock_ttl_sec=DEFAULT_SSE_CONNECTION_TIMEOUT if request.stream else 30,
            duplicate_detail="Duplicate direct tool request: idempotency_key is already processing.",
            duplicate_error_code=ERROR_CODE_DUPLICATE_IN_FLIGHT,
        )

        # Wrap *everything* between the lock acquisition and the existing
        # streaming/non-streaming try-finally blocks in this outer
        # try/finally so an exception in `run_kwargs` construction or
        # `tool.run()` releases the lock instead of leaking it for `ttl_sec`.
        # The streaming path hands the lifecycle to the detached stream so the
        # generator's own finally doesn't double-release the request lock.
        try:
            # Resolve the conversation now that the duplicate dedup gate has
            # passed. With ``idempotency_key`` set we stamp ``origin_id`` so
            # the same idempotent retry maps onto the same conversation row
            # even across processes/restarts (the in-memory lock above only
            # guards live concurrent requests).
            (
                conv_metadata,
                origin_type,
                origin_id,
                origin_metadata,
                access_grants,
                context_refs,
            ) = _conversation_creation_payload_from_request(
                request,
                default_origin_type="direct_tool_chat",
                default_surface="direct_tool",
                extra_metadata={
                    "direct_tool": True,
                    "tool_id": tool_id,
                    "tool_name": tool.name,
                },
            )
            if request.conversation_id is None and idempotency_key:
                origin_id = f"{agent_id}:{tool_id}:{idempotency_key}"
            conversation = (
                await _resolve_or_create_conversation(
                    requested_conversation_id=request.conversation_id,
                    current_user=current_user,
                    agent_id=agent_scope_id,
                    metadata=conv_metadata,
                    origin_type=origin_type,
                    origin_id=origin_id,
                    origin_metadata=origin_metadata,
                    access_grants=access_grants,
                    context_refs=context_refs,
                    managed_access_grant_sources=_managed_access_grant_sources_for_request(request),
                )
            ).conversation
            conversation_id = conversation.id
            # The same explicit debug flag gates phase rows and LLM request
            # snapshots via the request-scoped contextvar the run task inherits.
            persist_trace_phases = request.debug
            request_debug_capture.set(persist_trace_phases)
            lifecycle.runtime_call_id = build_call_id("tool")
            await _ensure_runtime_call_id_available(lifecycle.runtime_call_id)

            turn_lease = await _adopt_direct_root(
                lifecycle,
                current_user,
                conversation_id,
                message_id=message_id,
                agent_id=tool_owner_db_id,
                stream=request.stream,
                origin_type=origin_type,
            )

            try:
                tool_assignment_agent_id = tool_owner._tool_assignment_agent_id or tool_owner_db_id
                expected_fingerprints = (
                    tool_owner._tool_assignment_policy_fingerprints
                    if tool_owner._tool_assignment_policy_fingerprints is not None
                    else tool_owner._active_tool_policy_fingerprints
                )
                await require_active_agent_tools(
                    await get_database(),
                    tool_assignment_agent_id,
                    [tool.name],
                    expected_fingerprints,
                )
            except AgentToolAuthorityError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc

            async def _revalidate_tool_assignment() -> None:
                # Post-approval recheck: a tool disabled or policy-changed during
                # the approval wait must not execute. Raising here aborts through
                # the standard tool-error path.
                await require_active_agent_tools(
                    await get_database(),
                    tool_assignment_agent_id,
                    [tool.name],
                    expected_fingerprints,
                )

            locked_arguments = tool_owner.tool_manager.get_locked_arguments(tool.name)
            filled_arguments = await framework_filled_arguments(tool, request.arguments, locked_arguments)
            tool_seq = await ConversationService.reserve_conversation_part_seq_block(conversation_id, block_size=1)
            execution_part_started = False
            await ExecutionService.start_execution_part(
                call_id=lifecycle.runtime_call_id,
                conversation_id=conversation_id,
                tool_name=tool.name,
                part_type="tool_request",
                input_data=request.arguments,
                parent_call_id=None,
                root_call_id=lifecycle.runtime_call_id,
                display_metadata=tool.get_display_metadata() if hasattr(tool, "get_display_metadata") else None,
                seq=tool_seq,
                status="running",
                extra_metadata={FILLED_ARGUMENTS_KEY: filled_arguments} if filled_arguments else None,
            )
            execution_part_started = True

            request_context = _direct_tool_runtime_context(
                request,
                origin_type=origin_type,
                memory_enabled=memory_enabled,
                memory_policy=memory_policy,
            )
            run_kwargs: dict[str, Any] = {
                "input": request.arguments,
                "user_id": current_user.user_id,
                "call_id": lifecycle.runtime_call_id,
                "root_call_id": lifecycle.runtime_call_id,
                "conversation_id": conversation_id,
                "message_id": message_id,
                "stream": request.stream,
                "persist_trace_phases": persist_trace_phases,
                "runtime": build_tool_runtime_context(
                    call_id=lifecycle.runtime_call_id,
                    root_call_id=lifecycle.runtime_call_id,
                    conversation_id=conversation_id,
                    message_id=message_id,
                    agent_id=tool_assignment_agent_id,
                    request_context=request_context,
                ),
            }
            if tool_owner.tool_manager.has_approval_override(tool.name):
                run_kwargs["approval_config_override"] = tool_owner.tool_manager.get_approval_override(tool.name)
            if locked_arguments:
                run_kwargs["locked_arguments"] = locked_arguments
            run_kwargs["filled_arguments"] = filled_arguments
            run_kwargs["on_approved"] = _revalidate_tool_assignment
            run_kwargs["execution_guard"] = execution_guard(
                agent_id=tool_assignment_agent_id,
                tool_names={tool.name},
                expected_tool_fingerprints=expected_fingerprints,
            )
            event_generator = _serialized_chat_run(
                conversation_id=conversation_id,
                event_generator=_direct_tool_persisting_stream(
                    event_generator=tool.run(**run_kwargs),
                    conversation_id=conversation_id,
                    call_id=lifecycle.runtime_call_id,
                    execution_part_started=execution_part_started,
                ),
                turn_lease=turn_lease,
            )

            async def _build_direct_tool_response(
                events: list[Any], _final_status: str, _error: dict[str, Any] | None
            ) -> dict[str, Any]:
                return {"events": events, "conversation_id": conversation_id, "message_id": message_id}

            return await _execute_prepared_run(
                lifecycle=lifecycle,
                conversation_id=conversation_id,
                message_id=message_id,
                user_id=current_user.user_id,
                tenant_name=current_user.tenant_name,
                agent_id=getattr(tool_owner, "_db_agent_id", None),
                stream=request.stream,
                surface="direct_tool",
                event_generator=event_generator,
                schedule_memory=False,
                persist_error_on_failure=False,
                cancelled_message="Direct tool request was cancelled.",
                build_non_stream_response=_build_direct_tool_response,
                detached_description=f"detached direct tool execution {conversation_id}",
                include_trace_phases=request.debug,
            )
        finally:
            await lifecycle.release_lock_if_unhanded()

    except asyncio.CancelledError:
        await lifecycle.fail(status="cancelled", error_info=None)
        raise
    except RequestLockUnavailable:
        raise
    except (HTTPException, ApiError) as http_exc:
        http_error_info = _error_info(http_exc, lifecycle.runtime_call_id)
        await lifecycle.fail(status="failed", error_info=http_error_info)
        raise
    except Exception as e:
        internal_error_info = _error_info(e, lifecycle.runtime_call_id)
        await lifecycle.fail(
            status="failed",
            error_info=internal_error_info,
        )
        logger.exception("Error running tool")
        raise HTTPException(status_code=500, detail="Internal error") from e


@router.post("/agents/{agent_id}/sub-agents/{sub_agent_id}/run", name="run_sub_agent")
async def run_sub_agent_directly(
    request: SubAgentCallRequest,
    http_request: Request = None,  # type: ignore[assignment]
    id: str = Path(..., alias="agent_id", description="The parent agent id"),
    subagent_id: str = Path(..., alias="sub_agent_id", description="The sub-agent id"),
    current_user: AuthenticatedPrincipal = Security(
        get_current_principal,
        scopes=[MACHINE_AGENT_CHAT_SCOPE],
    ),
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
):
    """Run a sub-agent directly with the given message (tenant-scoped with bearer token)."""
    _persisted_conversation_id: str | None = None
    current_user = await get_execution_principal(http_request, current_user)
    lifecycle = _ExecutionLifecycle(tenant_name=current_user.tenant_name)
    try:
        require_user_or_scoped_machine_principal(
            current_user,
            required_scope=MACHINE_AGENT_CHAT_SCOPE,
            detail="Machine token is missing required scope for direct sub-agent execution.",
        )
        if request.retry_failed_turn:
            raise HTTPException(status_code=422, detail="Failed-turn retry is supported only by the chat endpoint.")
        user_settings, agent = await _init_authenticated_request(
            current_user=current_user,
            credentials=credentials,
            agent_id=id,
        )
        user_settings = merge_runtime_effective_settings(user_settings, current_user)
        requested_kb_ids = request.knowledge_bases
        try:
            apply_runtime_effective_resources_to_request(request, current_user)
        except ValueError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        parent_agent_db_id = _resolve_agent_db_id(agent, id)
        sub_agent = await require_sub_agent(agent, subagent_id)
        if not sub_agent.config.available:
            raise HTTPException(status_code=409, detail=f"Agent '{sub_agent.name}' is not available in this workspace.")
        if not resource_is_enabled_by_runtime_decisions(
            runtime_resource_decisions(current_user),
            resource_type="sub_agent",
            resource_name=sub_agent.name,
            resource_id=str(getattr(sub_agent, "id", None) or subagent_id),
        ):
            raise HTTPException(status_code=404, detail=f"Sub-agent '{subagent_id}' not found")
        if sub_agent._db_agent_id:
            set_agent_id(sub_agent._db_agent_id)
        set_agent_name(sub_agent.name)
        sub_agent_db_id = _resolve_agent_db_id(sub_agent, subagent_id)
        try:
            await require_active_sub_agent_relationships(
                await get_database(),
                parent_agent_db_id,
                [sub_agent_db_id],
                agent._active_sub_agent_fingerprints,
            )
        except InactiveSubAgentRelationshipError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        requested_conversation_id, message_id = extract_client_continuation_ids(request)
        request_lock_ttl_sec = DEFAULT_SSE_CONNECTION_TIMEOUT if request.stream else 30
        lifecycle = await _acquire_request_lock_and_slot(
            current_user=current_user,
            stream=request.stream,
            lock_conversation_id=requested_conversation_id,
            lock_message_id=message_id,
            lock_ttl_sec=request_lock_ttl_sec,
            duplicate_detail=(
                "Duplicate request: a previous direct sub-agent submission with this "
                "conversation_id and message_id is still processing. Wait for it to complete "
                "or fetch the conversation state via GET /api/v1/conversations/{conversation_id}/stream."
            ),
            duplicate_error_code=ERROR_CODE_DUPLICATE_IN_FLIGHT,
        )

        # New-thread requests skip the request lock because there is no stable
        # client conversation id to key on before the server-generated row
        # exists (the chat endpoint additionally dedups first submits via the
        # per-user new-thread lock namespace; that first-submit dedup is not
        # ported here — turn serialization for EXISTING conversations below is).
        # Origin-based dedup still catches same-origin retries during
        # resolution below.
        #
        # The conversation is persisted under the sub-agent's id so the
        # sub-agent's per-agent-scoped recall
        # (auto-recall + ``search_past_conversations`` + ``read_conversation``)
        # can see it on later turns. Sub-agent invocations from inside a
        # parent's turn keep the parent's conversation id — that path goes
        # through ``part_type='sub_agent'`` parts, not this endpoint.
        (
            conv_metadata,
            origin_type,
            origin_id,
            origin_metadata,
            access_grants,
            context_refs,
        ) = _conversation_creation_payload_from_request(
            request,
            default_origin_type="direct_sub_agent_chat",
            default_surface="direct_sub_agent",
            extra_metadata={
                "direct_sub_agent": True,
                "sub_agent_id": subagent_id,
            },
        )
        tool_preflight = _ToolPreflightState(memory_enabled=user_settings["capabilities"]["memoryEnabled"])
        # A fresh thread cannot have a goal, so reject invalid tool controls before creating it.
        # Continuations wait for the serialized goal snapshot below.
        if requested_conversation_id is None and origin_id is None and _request_needs_tool_validation(request):
            await _prepare_tool_preflight(
                None,
                state=tool_preflight,
                tool_catalog=sub_agent,
                request=request,
                current_user=current_user,
                surface="direct_sub_agent",
            )

        origin_sync_pending = False
        if requested_conversation_id is None and origin_id is not None:
            resolve_result = await _resolve_origin_conversation_before_sync(
                current_user=current_user,
                owner_user_id=current_user.user_id,
                agent_id=sub_agent_db_id,
                title="New Conversation",
                metadata=conv_metadata,
                origin_type=origin_type,
                origin_id=origin_id,
                origin_metadata=origin_metadata,
                access_grants=access_grants,
                context_refs=context_refs,
                before_origin_create=_tool_preflight_before_conversation_create(
                    state=tool_preflight,
                    tool_catalog=sub_agent,
                    request=request,
                    current_user=current_user,
                    surface="direct_sub_agent",
                ),
            )
            origin_sync_pending = _stage_existing_origin_sync(
                resolve_result,
                state=tool_preflight,
            )
        else:
            resolve_result = await _resolve_or_create_conversation(
                requested_conversation_id=requested_conversation_id,
                current_user=current_user,
                agent_id=sub_agent_db_id,
                metadata=conv_metadata,
                origin_type=origin_type,
                origin_id=origin_id,
                origin_metadata=origin_metadata,
                access_grants=access_grants,
                context_refs=context_refs,
                managed_access_grant_sources=_managed_access_grant_sources_for_request(request),
            )
        is_new_conversation = resolve_result.was_created
        conversation = resolve_result.conversation
        conversation_id = conversation.id
        # The explicit debug flag gates phase rows and LLM request snapshots via
        # the inherited request-scoped contextvar.
        persist_trace_phases = request.debug
        request_debug_capture.set(persist_trace_phases)
        tag_span("conversation_id", conversation_id)

        if not is_new_conversation and not request.regenerate_after_user_part_id:
            existing_response = await _existing_chat_response_payload(
                conversation_id,
                message_id,
                user_id=current_user.user_id,
            )
            if existing_response is not None:
                response = await _existing_chat_turn_response(
                    existing_response=existing_response,
                    stream=request.stream,
                    lock_lease=lifecycle.lock_lease,
                    sse_lease=lifecycle.take_sse_lease(),
                )
                lifecycle.hand_off()
                return response

        # Serialize turns on an existing conversation. This endpoint persists
        # into the same conversation tables as chat, so without the guard two
        # concurrent submits with DIFFERENT message_ids to one conversation
        # both pass the per-turn request lock and stream two interleaved
        # assistant answers into the same thread. Regenerate supersedes the
        # previous turn through the shared preparation path. Origin-keyed
        # creators also serialize because unique-key races can converge on one
        # row; only non-origin fresh conversations skip this guard.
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

        # Direct runs have no accepted-event split, but use the same serialized snapshot contract as chat.
        await _complete_tool_preflight_and_origin_sync(
            conversation,
            state=tool_preflight,
            tool_catalog=sub_agent,
            request=request,
            current_user=current_user,
            surface="direct_sub_agent",
            origin_sync_pending=origin_sync_pending,
            access_grants=access_grants,
            context_refs=context_refs,
            managed_access_grant_sources=_managed_access_grant_sources_for_request(request),
        )

        _apply_agent_defaults(request, user_settings, sub_agent)

        set_memory_policy(request.memory_policy, memory_enabled=user_settings["capabilities"]["memoryEnabled"])
        allowed_kb_ids = await resolve_requested_agent_knowledge_base_scope(
            agent_db_id=getattr(sub_agent, "_db_agent_id", None),
            agent_name=sub_agent.name,
            requested_kb_ids=requested_kb_ids,
            current_user=current_user,
            http_request=http_request,
            resolve_default_catalog=request.retrieval_mode != "tool_calls",
        )
        if allowed_kb_ids is not None:
            set_knowledge_bases(allowed_kb_ids)
        if request.skills is not None:
            set_skills(request.skills)
        if request.artifacts is not None:
            set_artifacts(request.artifacts)

        # Prime the streaming middleware's per-tenant artifact-type cache.
        await prime_tenant_artifact_types_best_effort(current_user.tenant_name)

        lifecycle.runtime_call_id = build_call_id("subagent")
        await _ensure_runtime_call_id_available(lifecycle.runtime_call_id)
        direct_turn_token: asyncio.Event | None = None
        if request.durable_cancellation:
            lifecycle.execution_resources = contextlib.AsyncExitStack()
            direct_turn_token, client_admission = await _register_owned_chat_root(
                resources=lifecycle.execution_resources,
                request=request,
                current_user=current_user,
                conversation_id=conversation_id,
                root_call_id=lifecycle.runtime_call_id,
                agent_id=sub_agent_db_id,
            )
            assert client_admission is not None
            await begin_client_request_execution(client_admission)

        await _settle_regenerated_turn(
            request,
            conversation_id=conversation_id,
            is_new_conversation=is_new_conversation,
            current_user=current_user,
        )
        try:
            # Reuse actual input admission before run creation: a duplicate is
            # resolved by the existing accepted-response branch, before taking a lease.
            admitted_input = await admit_agent_chat_input(
                request=request,
                current_user=current_user,
                agent=sub_agent,
                conversation_id=conversation_id,
                message_id=message_id,
                root_call_id=lifecycle.runtime_call_id,
            )
            turn_lease = await _adopt_direct_root(
                lifecycle,
                current_user,
                conversation_id,
                message_id=message_id,
                agent_id=sub_agent_db_id,
                stream=request.stream,
                origin_type=origin_type,
                client_call_id=request.call_id,
            )
            _persisted_conversation_id = conversation_id
            if direct_turn_token is not None and direct_turn_token.is_set():
                raise OperationCancelled(lifecycle.runtime_call_id, cancellation_token=direct_turn_token)
            if not is_new_conversation:
                conversation = await _reload_chat_conversation_for_turn(
                    conversation_id,
                    current_user=current_user,
                    agent_id=sub_agent_db_id,
                )
            prepared_run = await _prepare_agent_chat_run(
                request=request,
                current_user=current_user,
                agent=sub_agent,
                request_agent_id=subagent_id,
                agent_db_id=sub_agent_db_id,
                user_settings=user_settings,
                allowed_kb_ids=allowed_kb_ids,
                conversation=conversation,
                conversation_id=conversation_id,
                prepared_active_goal=tool_preflight.prepared_active_goal,
                message_id=message_id,
                is_new_conversation=is_new_conversation,
                origin_type=origin_type,
                root_call_id=lifecycle.runtime_call_id,
                gather_label="direct_sub_agent",
                kb_failure_label="Direct sub-agent knowledge base search",
                context_refs_failure_label="Direct sub-agent context reference resolution",
                log_label="direct sub-agent",
                admitted_input=admitted_input,
            )
        except HTTPException as exc:
            # Mirror the chat path: a duplicate-part retry that loses the DB
            # insert race replays the already-accepted turn's terminal payload
            # instead of surfacing a raw 409.
            if request.regenerate_after_user_part_id or not _is_duplicate_user_message_error(exc):
                raise
            existing_response = await _existing_chat_response_payload(
                conversation_id,
                message_id,
                user_id=current_user.user_id,
            )
            if existing_response is None:
                raise
            if lifecycle.run_id is not None:
                await lifecycle.fail(status="cancelled", error_info=None)
            if lifecycle.execution_resources is not None:
                await lifecycle.execution_resources.aclose()
                lifecycle.execution_resources = None
            response = await _existing_chat_turn_response(
                existing_response=existing_response,
                stream=request.stream,
                lock_lease=lifecycle.lock_lease,
                sse_lease=lifecycle.take_sse_lease(),
            )
            lifecycle.hand_off()
            return response
        if tool_preflight.approval_policy_context is not None:
            prepared_run.request_context.tool_approval_policies = tool_preflight.approval_policy_context
        kwargs = _build_runtime_kwargs(
            request,
            user_id=current_user.user_id,
            show_reasoning=user_settings["general"]["showReasoning"],
            # Pass through capability overrides so the
            # sub-agent body's overrides reach the runtime (mirrors chat).
            include_capability_overrides=True,
            include_llm_overrides=True,
        )

        guardrail_execution_plan = await prepare_prompt_guardrails(
            tenant=current_user.tenant_name,
            user_id=current_user.user_id,
            agent_id=sub_agent_db_id,
            conversation_id=conversation_id,
            message_id=message_id,
            root_call_id=lifecycle.runtime_call_id,
            run_id=lifecycle.run_id,
            user_text=request.message,
            target_user_seq=prepared_run.initial_seq - 1,
            target_assistant_seq=prepared_run.initial_seq,
            model_policy_overlay=runtime_model_policy_overlay(current_user),
        )

        async def _run_direct_sub_agent() -> AsyncIterator[Any]:
            async for event in sub_agent.execute_as_tool(
                message=prepared_run.agent_input,
                stream=request.stream,
                verbose=request.verbose,
                call_id=lifecycle.runtime_call_id,
                root_call_id=lifecycle.runtime_call_id,
                cancellation_token=direct_turn_token,
                conversation_id=conversation_id,
                message_id=message_id,
                conversation_history=prepared_run.conversation_history,
                history_preloaded=True,
                initial_seq=prepared_run.initial_seq,
                user_turn_started_at=prepared_run.user_turn_started_at,
                persist_trace_phases=persist_trace_phases,
                request_context=prepared_run.request_context,
                guardrail_execution_plan=guardrail_execution_plan,
                prompt_background_job_scheduled=True,
                guardrail_run_id=lifecycle.run_id,
                guardrail_user_prompt=request.message,
                **kwargs,
            ):
                yield event

        async def _guarded_direct_sub_agent() -> AsyncIterator[Any]:
            async with execution_start_guard(
                parent_agent_id=parent_agent_db_id,
                child_agent_ids={sub_agent_db_id},
                expected_relationship_fingerprints=agent._active_sub_agent_fingerprints,
            ):
                async for event in _run_direct_sub_agent():
                    yield event

        event_generator = _guarded_direct_sub_agent()

        async def _build_direct_sub_agent_response(
            events: list[Any], _final_status: str, _error: dict[str, Any] | None
        ) -> dict[str, Any]:
            return {"events": events, "conversation_id": conversation_id, "message_id": message_id}

        return await _execute_prepared_run(
            lifecycle=lifecycle,
            conversation_id=conversation_id,
            message_id=message_id,
            user_id=current_user.user_id,
            tenant_name=current_user.tenant_name,
            agent_id=getattr(sub_agent, "_db_agent_id", None),
            stream=request.stream,
            surface="direct_sub_agent",
            event_generator=_serialized_chat_run(
                conversation_id=conversation_id,
                event_generator=event_generator,
                turn_lease=turn_lease,
            ),
            schedule_memory=False,
            persist_error_on_failure=True,
            cancelled_message="Direct sub-agent request was cancelled.",
            build_non_stream_response=_build_direct_sub_agent_response,
            detached_description=f"detached direct sub-agent execution {conversation_id}",
            include_trace_phases=request.debug,
            active_goal_id=prepared_run.active_goal_id,
            active_goal_version=prepared_run.active_goal_version,
        )
    except OperationCancelled as exc:
        await _fail_unhanded_chat_turn(lifecycle, status="cancelled", error_info=None)
        raise HTTPException(status_code=409, detail="Execution was cancelled before dispatch.") from exc
    except asyncio.CancelledError:
        await _fail_unhanded_chat_turn(lifecycle, status="cancelled", error_info=None)
        raise
    except (PromptConfigReadTimeout, RequestLockUnavailable) as exc:
        await _fail_unhanded_chat_turn(
            lifecycle, status="failed", error_info=_error_info(exc, lifecycle.runtime_call_id)
        )
        raise
    except (HTTPException, ApiError) as http_exc:
        await _fail_unhanded_chat_turn(
            lifecycle,
            status="failed",
            error_info=_error_info(http_exc, lifecycle.runtime_call_id),
            error_conversation_id=_persisted_conversation_id,
            error_type=type(http_exc).__name__,
            error_message=_http_exception_message(http_exc),
        )
        raise
    except Exception as e:
        logger.exception("Error running sub-agent")
        await _fail_unhanded_chat_turn(
            lifecycle,
            status="failed",
            error_info=_error_info(e, lifecycle.runtime_call_id),
            error_conversation_id=_persisted_conversation_id,
            error_type=type(e).__name__,
            error_message=str(e),
        )
        raise HTTPException(status_code=500, detail="Internal error") from e
    finally:
        await lifecycle.release_lock_if_unhanded()


async def _adopt_direct_root(
    lifecycle: _ExecutionLifecycle,
    current_user: AuthenticatedPrincipal,
    conversation_id: str,
    *,
    message_id: str,
    agent_id: str,
    stream: bool,
    origin_type: str,
    client_call_id: str | None = None,
) -> RootTurnLease:
    """The actual required run owns preparation, execution and outer finalization."""
    if lifecycle.runtime_call_id is None:
        raise RuntimeError("Direct execution has no server call identity")
    try:
        lifecycle.run_id = await agent_chat_runtime.start_conversation_run(
            conversation_id=conversation_id,
            message_id=message_id,
            root_call_id=lifecycle.runtime_call_id,
            user_id=current_user.user_id,
            agent_id=agent_id,
            stream=stream,
            origin_type=origin_type,
            execution_kind="foreground",
            client_call_id=client_call_id,
        )
    except IntegrityError as exc:
        if sqlstate(exc) != PG_UNIQUE_VIOLATION or constraint_name(exc) != "uq_conversation_runs_open_message":
            raise
        raise conflict_error(
            error_code=ERROR_CODE_DUPLICATE_IN_FLIGHT,
            message="This turn is already accepted. Attach to the conversation stream or retry after it finishes.",
            extra={"conversation_id": conversation_id},
        ) from exc
    if lifecycle.run_id is None:
        raise HTTPException(status_code=503, detail="Persisted direct execution requires its durable run")
    await lifecycle.release_conversation_turn_lock()
    resources = lifecycle.execution_resources
    if resources is None:
        resources = contextlib.AsyncExitStack()
        await resources.__aenter__()
        lifecycle.execution_resources = resources
    try:
        async with agent_chat_runtime.conversation_run_freshness(lifecycle.run_id):
            lease = await resources.enter_async_context(
                hold_root_turn(
                    tenant_id=current_user.tenant_name,
                    conversation_id=conversation_id,
                    run_id=lifecycle.run_id,
                )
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
    resources.enter_context(bind_root_turn(lease))
    return lease
