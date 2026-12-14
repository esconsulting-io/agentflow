"""Shared direct sub-agent start use case for HTTP and durable dispatch."""

import asyncio
from collections.abc import AsyncIterator
import contextlib
from typing import Any

from fastapi import HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials
from sqlalchemy.exc import IntegrityError

from app.agent_start_service import (
    _ROOT_TURN_BUSY_RETRY_AFTER_SECONDS,
    _acquire_request_lock_and_slot,
    _conversation_creation_payload_from_request,
    _error_info,
    _ExecutionLifecycle,
    _existing_chat_turn_response,
    _fail_unhanded_chat_turn,
    _http_exception_message,
    _is_duplicate_user_message_error,
    _managed_access_grant_sources_for_request,
    _register_owned_chat_root,
    _request_needs_conversation_turn_serialization,
    _resolve_origin_conversation_before_sync,
    _serialized_chat_run,
    _settle_regenerated_turn,
    _stage_existing_origin_sync,
    apply_agent_defaults,
    build_runtime_kwargs,
    complete_tool_preflight_and_origin_sync,
    execute_prepared_run,
    guard_conversation_turn_serialization,
    init_authenticated_request,
    reload_chat_conversation_for_turn,
    resolve_or_create_conversation,
)
from app.agent_tool_preflight import (
    _prepare_tool_preflight,
    _request_needs_tool_validation,
    _tool_preflight_before_conversation_create,
    _ToolPreflightState,
)
from app.api_errors import ApiError
from app.endpoints.agent_lab_dispatch import require_agent_lab_credentials, require_agent_lab_dispatch
from app.endpoints.chat_preparation import (
    admit_agent_chat_input,
    prepare_agent_chat_run,
)
from app.endpoints.chat_replay import existing_chat_response_payload
from app.endpoints.execution_principal import get_execution_principal
from app.endpoints.knowledge_base_scope import resolve_requested_agent_knowledge_base_scope
from app.endpoints.principal_guards import (
    MACHINE_AGENT_CHAT_SCOPE,
    require_user_or_scoped_machine_principal,
)
from app.endpoints.shared import (
    ERROR_CODE_DUPLICATE_IN_FLIGHT,
    ERROR_CODE_ROOT_TURN_BUSY,
    SubAgentCallRequest,
    _resolve_agent_db_id,
    conflict_error,
    logger,
    require_sub_agent,
)
from app.middleware.auth0_middleware import (
    AuthenticatedPrincipal,
)
from app.runtime_call_ids import ensure_runtime_call_id_available
from framework.cancellation import OperationCancelled
from framework.catalog.agent_relationship_authority_service import (
    InactiveSubAgentRelationshipError,
    require_active_sub_agent_relationships,
)
from framework.context.tool_context import set_artifacts, set_knowledge_bases, set_memory_policy, set_skills
from framework.database._sqlstate import PG_UNIQUE_VIOLATION, constraint_name, sqlstate
from framework.database.connection import get_database
from framework.database.job_control.root_turn_authority import RootTurnLease
from framework.error_codes import ErrorCode
from framework.execution.request_lock import RequestLockUnavailable
from framework.execution.root_turn import RootTurnBusy, hold_root_turn
from framework.execution.root_turn_authority import bind_root_turn
from framework.execution.scoped_runtime import (
    apply_runtime_effective_resources_to_request,
    merge_runtime_effective_settings,
    resource_is_enabled_by_runtime_decisions,
    runtime_model_policy_overlay,
    runtime_resource_decisions,
)
from framework.guardrails.prompt_block import prepare_prompt_guardrails
from framework.observability.tracing import tag_span
from framework.observability.usage_context import set_agent_id, set_agent_name
from framework.services import agent_chat_runtime
from framework.services.client_request_cancellation import begin_client_request_execution
from framework.services.execution_guard import execution_start_guard
from framework.services.prompt_config_service import PromptConfigReadTimeout
from framework.streaming.agent_events import AgentDelivery
from framework.streaming.artifact_parsers import prime_tenant_artifact_types_best_effort
from framework.streaming.response import DEFAULT_SSE_CONNECTION_TIMEOUT
from framework.utils.kwargs_utils import build_call_id, extract_client_continuation_ids


async def start_sub_agent(
    request: SubAgentCallRequest,
    *,
    id: str,
    subagent_id: str,
    current_user: AuthenticatedPrincipal,
    credentials: HTTPAuthorizationCredentials | None = None,
    http_request: Request | None = None,
    delivery: AgentDelivery | None = None,
):
    """Run a sub-agent directly with the given message (tenant-scoped with bearer token)."""
    submitted_request = request.model_copy(deep=True)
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
            raise ApiError(
                422, ErrorCode.DIRECT_RETRY_UNSUPPORTED, "Failed-turn retry is supported only by the chat endpoint."
            )
        user_settings, agent = await init_authenticated_request(
            current_user=current_user,
            credentials=credentials,
            agent_id=id,
        )
        user_settings = merge_runtime_effective_settings(user_settings, current_user)
        requested_kb_ids = request.knowledge_bases
        try:
            apply_runtime_effective_resources_to_request(request, current_user)
        except ValueError as exc:
            raise ApiError(403, ErrorCode.RUNTIME_RESOURCES_DENIED, str(exc)) from exc
        parent_agent_db_id = _resolve_agent_db_id(agent, id)
        sub_agent = await require_sub_agent(agent, subagent_id)
        require_agent_lab_credentials(request, sub_agent, credentials)
        if not sub_agent.config.available:
            raise ApiError(
                409, ErrorCode.AGENT_UNAVAILABLE, f"Agent '{sub_agent.name}' is not available in this workspace."
            )
        if not resource_is_enabled_by_runtime_decisions(
            runtime_resource_decisions(current_user),
            resource_type="sub_agent",
            resource_name=sub_agent.name,
            resource_id=str(getattr(sub_agent, "id", None) or subagent_id),
        ):
            raise ApiError(404, ErrorCode.SUB_AGENT_NOT_FOUND, f"Sub-agent '{subagent_id}' not found")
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
            raise ApiError(409, ErrorCode.SUB_AGENT_RELATIONSHIP_INACTIVE, str(exc)) from exc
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
        tool_preflight = _ToolPreflightState(
            memory_enabled=user_settings["capabilities"]["memoryEnabled"],
            chat_search_enabled=user_settings["capabilities"]["chatSearchEnabled"],
        )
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
            resolve_result = await resolve_or_create_conversation(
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
        await require_agent_lab_dispatch(
            conversation,
            submitted_request,
            agent_id=sub_agent_db_id,
            kind="sub_agent",
            parent_agent_id=parent_agent_db_id,
        )
        conversation_id = conversation.id
        # Phase-trace rows are opt-in: only when the request explicitly asks for them.
        persist_trace_phases = request.debug
        tag_span("conversation_id", conversation_id)

        if not is_new_conversation and not request.regenerate_after_user_part_id:
            existing_response = await existing_chat_response_payload(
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
            await guard_conversation_turn_serialization(
                lifecycle=lifecycle,
                current_user=current_user,
                conversation_id=conversation_id,
                lock_ttl_sec=request_lock_ttl_sec,
            )

        # Direct runs have no accepted-event split, but use the same serialized snapshot contract as chat.
        await complete_tool_preflight_and_origin_sync(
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

        apply_agent_defaults(request, user_settings, sub_agent)

        if request.memory_policy is None:  # the agent defaults just resolved it; set_memory_policy raised the same
            raise TypeError("memory policy must be a MemoryPolicy")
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
        await ensure_runtime_call_id_available(lifecycle.runtime_call_id)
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
            turn_lease = await adopt_direct_root(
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
                conversation = await reload_chat_conversation_for_turn(
                    conversation_id,
                    current_user=current_user,
                    agent_id=sub_agent_db_id,
                )
            prepared_run = await prepare_agent_chat_run(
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
            existing_response = await existing_chat_response_payload(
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
        kwargs = build_runtime_kwargs(
            request,
            user_id=current_user.user_id,
            show_reasoning=user_settings["general"]["showReasoning"],
            # Pass through capability overrides so the
            # sub-agent body's overrides reach the runtime (mirrors chat).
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
                seq_block_end=prepared_run.seq_block_end,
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

        return await execute_prepared_run(
            delivery=delivery,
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
            build_non_stream_response=_build_direct_sub_agent_response,
            detached_description=f"detached direct sub-agent execution {conversation_id}",
            include_trace_phases=request.debug,
        )
    except OperationCancelled as exc:
        await _fail_unhanded_chat_turn(lifecycle, status="cancelled", error_info=None)
        raise ApiError(409, ErrorCode.DISPATCH_CANCELLED, "Execution was cancelled before dispatch.") from exc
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
        logger.exception("Error running sub-agent", event="sub_agent.run.failed")
        await _fail_unhanded_chat_turn(
            lifecycle,
            status="failed",
            error_info=_error_info(e, lifecycle.runtime_call_id),
            error_conversation_id=_persisted_conversation_id,
            error_type=type(e).__name__,
            error_message=str(e),
        )
        raise ApiError(500, ErrorCode.SUB_AGENT_RUN_FAILED, "Internal error") from e
    finally:
        await lifecycle.release_lock_if_unhanded()


async def adopt_direct_root(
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
        raise ApiError(503, ErrorCode.DIRECT_RUN_UNAVAILABLE, "Persisted direct execution requires its durable run")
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
        raise ApiError(
            503,
            ErrorCode.ROOT_TURN_BUSY,
            f"{ERROR_CODE_ROOT_TURN_BUSY}: Another turn on this conversation is still running. Retry shortly.",
            headers={"Retry-After": str(_ROOT_TURN_BUSY_RETRY_AFTER_SECONDS)},
        ) from exc
    resources.enter_context(bind_root_turn(lease))
    return lease
