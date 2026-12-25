"""Direct tool and sub-agent execution endpoints."""

import asyncio
from collections.abc import AsyncGenerator
import contextlib
from datetime import datetime
from typing import Any
import uuid

from fastapi import Depends, Header, HTTPException, Path, Request, Security
from fastapi.security import HTTPAuthorizationCredentials

from agentflow_core import conversation_part_store
from agentflow_core.agents.sub_agent import SubAgent
from agentflow_core.app.agent_start_service import (
    _acquire_request_lock_and_slot,
    _conversation_creation_payload_from_request,
    _error_info,
    _ExecutionLifecycle,
    _managed_access_grant_sources_for_request,
    _serialized_chat_run,
    execute_prepared_run,
    resolve_or_create_conversation,
)
from agentflow_core.app.api_errors import ApiError, legacy_detail_message
from agentflow_core.app.authorization import authorize, user_or_machine_scope
from agentflow_core.app.endpoints.agent_lab_dispatch import require_agent_lab_dispatch
from agentflow_core.app.endpoints.chat_preparation import (
    _resolve_automated_turn,
)
from agentflow_core.app.endpoints.detached_stream import agent_turn_http_response
from agentflow_core.app.endpoints.execution import router
from agentflow_core.app.endpoints.execution_principal import get_execution_principal
from agentflow_core.app.endpoints.knowledge_base_scope import resolve_requested_agent_knowledge_base_scope
from agentflow_core.app.endpoints.principal_guards import MACHINE_AGENT_CHAT_SCOPE
from agentflow_core.app.endpoints.request_context import set_request_tool_context as _set_request_tool_context
from agentflow_core.app.endpoints.shared import (
    ERROR_CODE_DUPLICATE_IN_FLIGHT,
    SubAgentCallRequest,
    ToolCallRequest,
    _resolve_agent_db_id,
    get_agent_by_id,
    logger,
)
from agentflow_core.app.middleware.auth import get_current_principal, security
from agentflow_core.app.runtime_call_ids import ensure_runtime_call_id_available
from agentflow_core.app.sub_agent_start_service import adopt_direct_root, start_sub_agent
from agentflow_core.catalog.agent_tool_assignment_service import (
    AgentToolAuthorityError,
    require_active_agent_tools,
)
from agentflow_core.catalog.execution_guard import execution_guard
from agentflow_core.chat_runs import agent_chat_runtime
from agentflow_core.context.tool_context import get_knowledge_base_scope, get_user_id, set_knowledge_bases
from agentflow_core.database.connection import get_database
from agentflow_core.error_codes import ErrorCode
from agentflow_core.exceptions import ToolExecutionError
from agentflow_core.execution.recording import ExecutionService
from agentflow_core.execution.request_lock import RequestLockUnavailable
from agentflow_core.execution.runtime_context import RuntimeContext
from agentflow_core.execution.scoped_runtime import (
    effective_memory_policy,
    executable_is_enabled_by_runtime_decisions,
    resource_is_enabled_by_runtime_decisions,
    runtime_resource_decisions,
)
from agentflow_core.execution_contract import (
    FILLED_ARGUMENTS_KEY,
    HANDLER_COMPLETE_EXECUTION_PART,
    TERMINAL_OUTCOME_USER_STOPPED,
    build_execution_part_id,
    terminal_outcome_from_metadata,
)
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.installation.tool_runtime_policy import require_tool_runtime_enabled
from agentflow_core.memory_policy import MEMORY_TOOL_NAMES, MemoryPolicy
from agentflow_core.models.executable import Event, EventType
from agentflow_core.observability.usage_context import set_agent_id, set_agent_name
from agentflow_core.outbox_service import enqueue_outbox, enqueue_outbox_and_apply
from agentflow_core.security.redaction import exception_log_data
from agentflow_core.settings.run_preferences import load_run_memory_capabilities
from agentflow_core.stored_tool_results import sub_agent_result_for_parent, tool_result_to_storage
from agentflow_core.streaming.response import DEFAULT_SSE_CONNECTION_TIMEOUT
from agentflow_core.streaming.run_contract import RUN_SSE_MEDIA, DirectRunReceipt
from agentflow_core.tool_auth import require_tool_runtime_policy
from agentflow_core.tools.argument_locks import framework_filled_arguments
from agentflow_core.tools.foreground_approvals import foreground_tool_approval_events, foreground_tool_approval_scope
from agentflow_core.tools.runtime_context import build_tool_runtime_context
from agentflow_core.tools.tool import Tool
from agentflow_core.utils.async_tasks import bounded_gather
from agentflow_core.utils.datetime_utils import utc_now_aware
from agentflow_core.utils.kwargs_utils import build_call_id
from agentflow_core.utils.serialization import safe_json_serialize
from agentflow_core.utils.validation import is_unpadded_str


def _direct_tool_idempotency_key(request: ToolCallRequest, idempotency_key_header: str | None) -> str | None:
    if request.idempotency_key is not None:
        return request.idempotency_key
    if idempotency_key_header is None:
        return None
    if not idempotency_key_header:
        raise ApiError(422, ErrorCode.INVALID_IDEMPOTENCY_KEY, "Idempotency-Key must be a non-empty string")
    if not is_unpadded_str(idempotency_key_header):
        raise ApiError(
            422, ErrorCode.INVALID_IDEMPOTENCY_KEY, "Idempotency-Key cannot include leading or trailing whitespace"
        )
    return idempotency_key_header


def _reject_direct_tool_non_blocking(request: ToolCallRequest) -> None:
    """Direct tool execution is synchronous; background dispatch belongs to agent tool calls."""
    if "blocking" in request.arguments and request.arguments["blocking"] is not True:
        raise ApiError(
            400,
            ErrorCode.BLOCKING_TOOL_REQUIRED,
            "Direct tool execution only supports blocking=true; omit blocking or set it to true.",
        )


def _direct_tool_runtime_context(
    request: ToolCallRequest,
    *,
    origin_type: str,
    memory_enabled: bool,
    chat_search_enabled: bool = False,
    memory_policy: MemoryPolicy,
) -> RuntimeContext:
    return RuntimeContext(
        memory_enabled=memory_enabled,
        chat_search_enabled=chat_search_enabled,
        memory_policy=memory_policy,
        knowledge_base_scope=get_knowledge_base_scope(),
        tool_approval_policies=_direct_tool_approval_policy_context(request.tool_approval_policies),
        automated=_resolve_automated_turn(request.automated, origin_type),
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
    apply_completion: bool = False,
    is_sub_agent: bool = False,
) -> None:
    if is_sub_agent:
        output_data = tool_result_to_storage(sub_agent_result_for_parent(result))
    else:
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
        if is_sub_agent and status in {"failed", "cancelled"}:
            payload["descendant_cancellation"] = {
                "conversation_id": conversation_id,
                "parent_call_id": call_id,
                "user_id": get_user_id(),
            }
        if apply_completion:
            await enqueue_outbox_and_apply(HANDLER_COMPLETE_EXECUTION_PART, payload)
        else:
            await enqueue_outbox(HANDLER_COMPLETE_EXECUTION_PART, payload)
    except Exception as exc:  # noqa: BLE001 - surface every durable completion failure with its execution identity
        raise RuntimeError(
            f"Failed to durably complete direct tool execution conversation_id={conversation_id} call_id={call_id}"
        ) from exc


async def _direct_tool_persisting_stream(
    *,
    event_generator: Any,
    conversation_id: str,
    call_id: str,
    execution_part_started: bool,
    apply_completion: bool = False,
    is_sub_agent: bool = False,
) -> AsyncGenerator[Any, None]:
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
        completed_at = utc_now_aware()
        completion_attempted = True
        await _complete_direct_tool_execution_part(
            conversation_id=conversation_id,
            call_id=call_id,
            result=result,
            error_info=error_info,
            status=status,
            completed_at=completed_at,
            extra_metadata=extra_metadata,
            apply_completion=apply_completion,
            is_sub_agent=is_sub_agent,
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
            except Exception as record_exc:  # noqa: BLE001 - preserve the original execution or cancellation failure during finalization
                logger.warning(
                    "record_completion failed during cancellation",
                    event="direct_run.record_completion.failed_on_cancel",
                    data=exception_log_data(record_exc),
                    exc_info=True,
                )
        raise
    except Exception as exc:  # noqa: BLE001 - preserve the original execution or cancellation failure during finalization
        # Same guard: preserve the original exception's identity even if
        # the completion write fails.
        if not completion_recorded and not completion_attempted:
            try:
                await record_completion(
                    result=None,
                    error_info=_error_info(exc, call_id),
                    status="failed",
                )
            except Exception as record_exc:  # noqa: BLE001 - preserve the original execution or cancellation failure during finalization
                logger.warning(
                    "record_completion failed during error handling",
                    event="direct_run.record_completion.failed_on_error",
                    data=exception_log_data(record_exc),
                    exc_info=True,
                )
        raise
    else:
        if not completion_recorded and not completion_attempted:
            await record_completion(result=None, error_info=None, status="completed")


@router.post(
    "/agents/{agent_id}/tools/{tool_id}/run",
    name="run_tool",
    responses={200: {"model": DirectRunReceipt, "content": {"text/event-stream": RUN_SSE_MEDIA}}},
)
async def run_tool_directly(
    request: ToolCallRequest,
    http_request: Request = None,  # type: ignore[assignment]
    agent_id: str = Path(..., description="The agent ID"),
    tool_id: str = Path(..., description="The tool ID or name"),
    idempotency_key_header: str | None = Header(None, alias="Idempotency-Key"),
    current_user: AuthenticatedPrincipal = authorize(
        user_or_machine_scope(MACHINE_AGENT_CHAT_SCOPE),
        detail="Machine token is missing required scope for direct tool execution.",
        principal=Security(get_current_principal, scopes=[MACHINE_AGENT_CHAT_SCOPE]),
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
        await _set_request_tool_context(
            current_user=current_user,
            credentials=credentials,
        )

        tool, tool_owner, memory_capabilities, memory_policy, agent_scope_id = await _resolve_direct_tool(
            agent_id=agent_id, current_user=current_user, tool_id=tool_id, request=request
        )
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
            conversation_id, origin_type = await _resolve_direct_tool_conversation(
                request=request,
                tool_id=tool_id,
                tool=tool,
                idempotency_key=idempotency_key,
                agent_id=agent_id,
                current_user=current_user,
                agent_scope_id=agent_scope_id,
            )
            # Phase-trace rows are opt-in: only when the request explicitly asks for them.
            return await _execute_direct_tool(
                request=request,
                lifecycle=lifecycle,
                current_user=current_user,
                conversation_id=conversation_id,
                message_id=message_id,
                tool_owner_db_id=tool_owner_db_id,
                origin_type=origin_type,
                tool_owner=tool_owner,
                tool=tool,
                tool_id=tool_id,
                memory_capabilities=memory_capabilities,
                memory_policy=memory_policy,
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
        logger.exception("Error running tool", event="direct_run.tool.failed")
        raise ApiError(500, ErrorCode.DIRECT_TOOL_FAILED, "Internal error") from e


async def _resolve_direct_tool(
    *, agent_id: str, current_user: AuthenticatedPrincipal, tool_id: str, request: ToolCallRequest
):
    agent = await get_agent_by_id(agent_id)
    resource_decisions = runtime_resource_decisions(current_user)
    if not executable_is_enabled_by_runtime_decisions(
        resource_decisions,
        executable=agent,
        resource_name=agent.name,
    ):
        raise ApiError(404, ErrorCode.AGENT_NOT_FOUND, f"Agent with ID '{agent_id}' not found")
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
        sub_agents = await bounded_gather(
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
        raise ApiError(404, ErrorCode.TOOL_NOT_FOUND, f"Tool '{tool_id}' not found")
    if tool_owner is not agent and not resource_is_enabled_by_runtime_decisions(
        resource_decisions,
        resource_type="sub_agent",
        resource_name=tool_owner.name,
        resource_id=str(getattr(tool_owner, "id", None) or tool_owner.name),
    ):
        raise ApiError(404, ErrorCode.TOOL_NOT_FOUND, f"Tool '{tool_id}' not found")
    if isinstance(tool, SubAgent):  # The only executable whose role is SUB_AGENT.
        raise ApiError(
            400,
            ErrorCode.SUB_AGENT_ROUTE_REQUIRED,
            f"'{tool.name}' is a sub-agent. Use "
            f"/api/v1/agents/{agent_id}/sub-agents/{tool.id}/run for direct sub-agent execution.",
        )
    if not executable_is_enabled_by_runtime_decisions(
        resource_decisions,
        executable=tool,
        resource_name=tool.name,
    ):
        raise ApiError(404, ErrorCode.TOOL_NOT_FOUND, f"Tool '{tool_id}' not found")

    try:
        require_tool_runtime_enabled(tool.name)
    except ToolExecutionError as exc:
        error_detail = {"error_type": exc.error_type, "message": exc.message, "retryable": False}
        raise ApiError(
            403,
            ErrorCode.TOOL_RUNTIME_DISABLED,
            legacy_detail_message(error_detail),
            error_detail,
            legacy_detail=error_detail,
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
        raise ApiError(400, ErrorCode.TOOL_RUNTIME_POLICY_INVALID, str(exc)) from exc
    memory_capabilities = await load_run_memory_capabilities(current_user.user_id, current_user)
    # With memory off the memory tools are hidden, here as in agent runs.
    if not memory_capabilities["memory_enabled"] and tool.name in MEMORY_TOOL_NAMES:
        raise ApiError(404, ErrorCode.TOOL_NOT_FOUND, f"Tool '{tool_id}' not found")
    memory_policy = effective_memory_policy(
        tool_owner.config.memory_policy,
        None,
        current_user,
        **memory_capabilities,
    )
    agent_scope_id = _resolve_agent_db_id(agent, agent_id)
    return tool, tool_owner, memory_capabilities, memory_policy, agent_scope_id


async def _resolve_direct_tool_conversation(
    *,
    request: ToolCallRequest,
    tool_id: str,
    tool,
    idempotency_key,
    agent_id: str,
    current_user: AuthenticatedPrincipal,
    agent_scope_id,
):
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
        await resolve_or_create_conversation(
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
    await require_agent_lab_dispatch(conversation, None, agent_id=agent_scope_id, kind="tool")
    conversation_id = conversation.id
    return conversation_id, origin_type


async def _direct_tool_assignment_guard(tool_owner, tool_owner_db_id, tool):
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
        raise ApiError(409, ErrorCode.TOOL_AUTHORITY_CHANGED, str(exc)) from exc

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

    return _revalidate_tool_assignment, tool_assignment_agent_id, expected_fingerprints


async def _execute_direct_tool(
    *,
    request: ToolCallRequest,
    lifecycle,
    current_user: AuthenticatedPrincipal,
    conversation_id,
    message_id,
    tool_owner_db_id,
    origin_type,
    tool_owner,
    tool,
    tool_id: str,
    memory_capabilities,
    memory_policy,
):
    persist_trace_phases = request.debug
    lifecycle.runtime_call_id = build_call_id("tool")
    await ensure_runtime_call_id_available(lifecycle.runtime_call_id)

    turn_lease = await adopt_direct_root(
        lifecycle,
        current_user,
        conversation_id,
        message_id=message_id,
        agent_id=tool_owner_db_id,
        stream=request.stream,
        origin_type=origin_type,
    )

    _revalidate_tool_assignment, tool_assignment_agent_id, expected_fingerprints = await _direct_tool_assignment_guard(
        tool_owner, tool_owner_db_id, tool
    )

    if not isinstance(tool, Tool):  # Sub-agents were refused above; every other registered callable is a Tool.
        raise TypeError(f"Registered tool '{tool_id}' is a {type(tool).__name__}, not a Tool")
    locked_arguments = tool_owner.tool_manager.get_locked_arguments(tool.name)
    filled_arguments = await framework_filled_arguments(tool, request.arguments, locked_arguments)
    tool_seq = await conversation_part_store.reserve_conversation_part_seq_block(conversation_id)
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
        **memory_capabilities,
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
        "initial_seq": tool_seq + 1,
        "seq_block_end": tool_seq + conversation_part_store.DEFAULT_SEQ_BLOCK_SIZE,
        "runtime": build_tool_runtime_context(
            call_id=lifecycle.runtime_call_id,
            root_call_id=lifecycle.runtime_call_id,
            conversation_id=conversation_id,
            message_id=message_id,
            agent_id=tool_assignment_agent_id,
            request_context=request_context,
            arguments_from_user=True,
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
    tool_events = _direct_tool_persisting_stream(
        event_generator=tool.run(**run_kwargs),
        conversation_id=conversation_id,
        call_id=lifecycle.runtime_call_id,
        execution_part_started=execution_part_started,
    )
    approval_scope = foreground_tool_approval_scope(
        agent_id=tool_assignment_agent_id,
        tool_assignment_agent_id=tool_assignment_agent_id,
        tool=tool,
        request_part_id=build_execution_part_id(conversation_id, lifecycle.runtime_call_id),
        request_context=request_context,
        runtime=run_kwargs["runtime"],
        fingerprints=expected_fingerprints,
        persist_trace_phases=persist_trace_phases,
    )
    if approval_scope is not None:
        tool_events = foreground_tool_approval_events(tool_events, approval_scope)
    event_generator = _serialized_chat_run(
        conversation_id=conversation_id,
        event_generator=tool_events,
        turn_lease=turn_lease,
    )

    async def _build_direct_tool_response(
        events: list[Any], _final_status: str, _error: dict[str, Any] | None
    ) -> dict[str, Any]:
        return {"events": events, "conversation_id": conversation_id, "message_id": message_id}

    return await execute_prepared_run(
        delivery=agent_turn_http_response,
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
        build_non_stream_response=_build_direct_tool_response,
        detached_description=f"detached direct tool execution {conversation_id}",
        include_trace_phases=request.debug,
    )


@router.post(
    "/agents/{agent_id}/sub-agents/{sub_agent_id}/run",
    name="run_sub_agent",
    responses={200: {"model": DirectRunReceipt, "content": {"text/event-stream": RUN_SSE_MEDIA}}},
)
async def run_sub_agent_directly(
    request: SubAgentCallRequest,
    http_request: Request = None,  # type: ignore[assignment]
    id: str = Path(..., alias="agent_id", description="The parent agent id"),
    subagent_id: str = Path(..., alias="sub_agent_id", description="The sub-agent id"),
    # start_sub_agent re-checks the same rule for its other (in-process) callers.
    current_user: AuthenticatedPrincipal = authorize(
        user_or_machine_scope(MACHINE_AGENT_CHAT_SCOPE),
        detail="Machine token is missing required scope for direct sub-agent execution.",
        principal=Security(get_current_principal, scopes=[MACHINE_AGENT_CHAT_SCOPE]),
    ),
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
):
    return await start_sub_agent(
        request,
        delivery=agent_turn_http_response,
        id=id,
        subagent_id=subagent_id,
        current_user=current_user,
        credentials=credentials,
        http_request=http_request,
    )
