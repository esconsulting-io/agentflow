"""Shared direct sub-agent start use case for HTTP and durable dispatch."""

import asyncio
from collections.abc import AsyncIterator
import contextlib
from dataclasses import dataclass
from typing import Any

from fastapi import HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials
from sqlalchemy.exc import IntegrityError

from agentflow_core.app.agent_start_service import (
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
from agentflow_core.app.agent_tool_preflight import (
    _prepare_tool_preflight,
    _request_needs_tool_validation,
    _tool_preflight_before_conversation_create,
    _ToolPreflightState,
)
from agentflow_core.app.api_errors import ApiError
from agentflow_core.app.endpoints.agent_lab_dispatch import require_agent_lab_credentials, require_agent_lab_dispatch
from agentflow_core.app.endpoints.chat_preparation import (
    admit_agent_chat_input,
    prepare_agent_chat_run,
)
from agentflow_core.app.endpoints.chat_replay import existing_chat_response_payload
from agentflow_core.app.endpoints.execution_principal import get_execution_principal
from agentflow_core.app.endpoints.knowledge_base_scope import resolve_requested_agent_knowledge_base_scope
from agentflow_core.app.endpoints.principal_guards import (
    MACHINE_AGENT_CHAT_SCOPE,
    require_user_or_scoped_machine_principal,
)
from agentflow_core.app.endpoints.shared import (
    ERROR_CODE_DUPLICATE_IN_FLIGHT,
    ERROR_CODE_ROOT_TURN_BUSY,
    SubAgentCallRequest,
    _resolve_agent_db_id,
    conflict_error,
    logger,
    require_sub_agent,
)
from agentflow_core.app.runtime_call_ids import ensure_runtime_call_id_available
from agentflow_core.batch.client_request_cancellation import begin_client_request_execution
from agentflow_core.cancellation import OperationCancelled
from agentflow_core.catalog.agent_relationship_authority_service import (
    InactiveSubAgentRelationshipError,
    require_active_sub_agent_relationships,
)
from agentflow_core.catalog.execution_guard import execution_start_guard
from agentflow_core.chat_runs import agent_chat_runtime
from agentflow_core.context.tool_context import set_artifacts, set_knowledge_bases, set_memory_policy, set_skills
from agentflow_core.database._sqlstate import PG_UNIQUE_VIOLATION, constraint_name, sqlstate
from agentflow_core.database.connection import get_database
from agentflow_core.database.job_control.root_turn_authority import RootTurnLease
from agentflow_core.error_codes import ErrorCode
from agentflow_core.execution.request_lock import RequestLockUnavailable
from agentflow_core.execution.root_turn import RootTurnBusy, hold_root_turn
from agentflow_core.execution.root_turn_authority import bind_root_turn
from agentflow_core.execution.scoped_runtime import (
    apply_runtime_effective_resources_to_request,
    merge_runtime_effective_settings,
    resource_is_enabled_by_runtime_decisions,
    runtime_model_policy_overlay,
    runtime_resource_decisions,
)
from agentflow_core.guardrails.prompt_block import prepare_prompt_guardrails
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.observability.tracing import tag_span
from agentflow_core.observability.usage_context import set_agent_id, set_agent_name
from agentflow_core.prompts.prompt_config_service import PromptConfigReadTimeout
from agentflow_core.streaming.agent_events import AgentDelivery
from agentflow_core.streaming.artifact_parsers import prime_tenant_artifact_types_best_effort
from agentflow_core.streaming.response import DEFAULT_SSE_CONNECTION_TIMEOUT
from agentflow_core.utils.kwargs_utils import build_call_id, extract_client_continuation_ids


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
    return await _SubAgentRun(
        request=request,
        id=id,
        subagent_id=subagent_id,
        current_user=current_user,
        credentials=credentials,
        http_request=http_request,
        delivery=delivery,
    ).execute()


@dataclass(eq=False, repr=False)
class _SubAgentRun:
    """Own the locks and admitted input for one direct sub-agent request."""

    request: SubAgentCallRequest
    id: str
    subagent_id: str
    current_user: AuthenticatedPrincipal
    credentials: HTTPAuthorizationCredentials | None
    http_request: Request | None
    delivery: AgentDelivery | None

    async def execute(self):
        self.submitted_request = self.request.model_copy(deep=True)
        self._persisted_conversation_id: str | None = None
        self.current_user = await get_execution_principal(self.http_request, self.current_user)
        self.lifecycle = _ExecutionLifecycle(tenant_name=self.current_user.tenant_name)
        try:
            await self._resolve_sub_agent()
            self.requested_conversation_id, self.message_id = extract_client_continuation_ids(self.request)
            self.request_lock_ttl_sec = DEFAULT_SSE_CONNECTION_TIMEOUT if self.request.stream else 30
            self.lifecycle = await _acquire_request_lock_and_slot(
                current_user=self.current_user,
                stream=self.request.stream,
                lock_conversation_id=self.requested_conversation_id,
                lock_message_id=self.message_id,
                lock_ttl_sec=self.request_lock_ttl_sec,
                duplicate_detail=(
                    "Duplicate request: a previous direct sub-agent submission with this "
                    "conversation_id and message_id is still processing. Wait for it to complete "
                    "or fetch the conversation state via GET /api/v1/conversations/{conversation_id}/stream."
                ),
                duplicate_error_code=ERROR_CODE_DUPLICATE_IN_FLIGHT,
            )

            await self._resolve_conversation()

            if not self.is_new_conversation and not self.request.regenerate_after_user_part_id:
                existing_response = await existing_chat_response_payload(
                    self.conversation_id,
                    self.message_id,
                    user_id=self.current_user.user_id,
                )
                if existing_response is not None:
                    response = await _existing_chat_turn_response(
                        existing_response=existing_response,
                        stream=self.request.stream,
                        lock_lease=self.lifecycle.lock_lease,
                        sse_lease=self.lifecycle.take_sse_lease(),
                    )
                    self.lifecycle.hand_off()
                    return response

            await self._prepare_resources()

            replay = await self._admit_turn()
            if replay is not None:
                return replay
            return await self._dispatch()
        except OperationCancelled as exc:
            await _fail_unhanded_chat_turn(self.lifecycle, status="cancelled", error_info=None)
            raise ApiError(409, ErrorCode.DISPATCH_CANCELLED, "Execution was cancelled before dispatch.") from exc
        except asyncio.CancelledError:
            await _fail_unhanded_chat_turn(self.lifecycle, status="cancelled", error_info=None)
            raise
        except (PromptConfigReadTimeout, RequestLockUnavailable) as exc:
            await _fail_unhanded_chat_turn(
                self.lifecycle, status="failed", error_info=_error_info(exc, self.lifecycle.runtime_call_id)
            )
            raise
        except (HTTPException, ApiError) as http_exc:
            await _fail_unhanded_chat_turn(
                self.lifecycle,
                status="failed",
                error_info=_error_info(http_exc, self.lifecycle.runtime_call_id),
                error_conversation_id=self._persisted_conversation_id,
                error_type=type(http_exc).__name__,
                error_message=_http_exception_message(http_exc),
            )
            raise
        except Exception as e:
            logger.exception("Error running sub-agent", event="sub_agent.run.failed")
            await _fail_unhanded_chat_turn(
                self.lifecycle,
                status="failed",
                error_info=_error_info(e, self.lifecycle.runtime_call_id),
                error_conversation_id=self._persisted_conversation_id,
                error_type=type(e).__name__,
                error_message=str(e),
            )
            raise ApiError(500, ErrorCode.SUB_AGENT_RUN_FAILED, "Internal error") from e
        finally:
            await self.lifecycle.release_lock_if_unhanded()

    async def _resolve_sub_agent(self) -> None:
        require_user_or_scoped_machine_principal(
            self.current_user,
            required_scope=MACHINE_AGENT_CHAT_SCOPE,
            detail="Machine token is missing required scope for direct sub-agent execution.",
        )
        if self.request.retry_failed_turn:
            raise ApiError(
                422, ErrorCode.DIRECT_RETRY_UNSUPPORTED, "Failed-turn retry is supported only by the chat endpoint."
            )
        self.user_settings, self.agent = await init_authenticated_request(
            current_user=self.current_user,
            credentials=self.credentials,
            agent_id=self.id,
        )
        self.user_settings = merge_runtime_effective_settings(self.user_settings, self.current_user)
        self.requested_kb_ids = self.request.knowledge_bases
        try:
            apply_runtime_effective_resources_to_request(self.request, self.current_user)
        except ValueError as exc:
            raise ApiError(403, ErrorCode.RUNTIME_RESOURCES_DENIED, str(exc)) from exc
        self.parent_agent_db_id = _resolve_agent_db_id(self.agent, self.id)
        self.sub_agent = await require_sub_agent(self.agent, self.subagent_id)
        require_agent_lab_credentials(self.request, self.sub_agent, self.credentials)
        if not self.sub_agent.config.available:
            raise ApiError(
                409, ErrorCode.AGENT_UNAVAILABLE, f"Agent '{self.sub_agent.name}' is not available in this workspace."
            )
        if not resource_is_enabled_by_runtime_decisions(
            runtime_resource_decisions(self.current_user),
            resource_type="sub_agent",
            resource_name=self.sub_agent.name,
            resource_id=str(getattr(self.sub_agent, "id", None) or self.subagent_id),
        ):
            raise ApiError(404, ErrorCode.SUB_AGENT_NOT_FOUND, f"Sub-agent '{self.subagent_id}' not found")
        if self.sub_agent._db_agent_id:
            set_agent_id(self.sub_agent._db_agent_id)
        set_agent_name(self.sub_agent.name)
        self.sub_agent_db_id = _resolve_agent_db_id(self.sub_agent, self.subagent_id)
        try:
            await require_active_sub_agent_relationships(
                await get_database(),
                self.parent_agent_db_id,
                [self.sub_agent_db_id],
                self.agent._active_sub_agent_fingerprints,
            )
        except InactiveSubAgentRelationshipError as exc:
            raise ApiError(409, ErrorCode.SUB_AGENT_RELATIONSHIP_INACTIVE, str(exc)) from exc

    async def _resolve_conversation(self) -> None:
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
            self.origin_type,
            self.origin_id,
            origin_metadata,
            self.access_grants,
            self.context_refs,
        ) = _conversation_creation_payload_from_request(
            self.request,
            default_origin_type="direct_sub_agent_chat",
            default_surface="direct_sub_agent",
            extra_metadata={
                "direct_sub_agent": True,
                "sub_agent_id": self.subagent_id,
            },
        )
        self.tool_preflight = _ToolPreflightState(
            memory_enabled=self.user_settings["capabilities"]["memoryEnabled"],
            chat_search_enabled=self.user_settings["capabilities"]["chatSearchEnabled"],
        )
        # A fresh thread cannot have a goal, so reject invalid tool controls before creating it.
        # Continuations wait for the serialized goal snapshot below.
        if (
            self.requested_conversation_id is None
            and self.origin_id is None
            and _request_needs_tool_validation(self.request)
        ):
            await _prepare_tool_preflight(
                None,
                state=self.tool_preflight,
                tool_catalog=self.sub_agent,
                request=self.request,
                current_user=self.current_user,
                surface="direct_sub_agent",
            )

        self.origin_sync_pending = False
        if self.requested_conversation_id is None and self.origin_id is not None:
            resolve_result = await _resolve_origin_conversation_before_sync(
                current_user=self.current_user,
                owner_user_id=self.current_user.user_id,
                agent_id=self.sub_agent_db_id,
                title="New Conversation",
                metadata=conv_metadata,
                origin_type=self.origin_type,
                origin_id=self.origin_id,
                origin_metadata=origin_metadata,
                access_grants=self.access_grants,
                context_refs=self.context_refs,
                before_origin_create=_tool_preflight_before_conversation_create(
                    state=self.tool_preflight,
                    tool_catalog=self.sub_agent,
                    request=self.request,
                    current_user=self.current_user,
                    surface="direct_sub_agent",
                ),
            )
            self.origin_sync_pending = _stage_existing_origin_sync(
                resolve_result,
                state=self.tool_preflight,
            )
        else:
            resolve_result = await resolve_or_create_conversation(
                requested_conversation_id=self.requested_conversation_id,
                current_user=self.current_user,
                agent_id=self.sub_agent_db_id,
                metadata=conv_metadata,
                origin_type=self.origin_type,
                origin_id=self.origin_id,
                origin_metadata=origin_metadata,
                access_grants=self.access_grants,
                context_refs=self.context_refs,
                managed_access_grant_sources=_managed_access_grant_sources_for_request(self.request),
            )
        self.is_new_conversation = resolve_result.was_created
        self.conversation = resolve_result.conversation
        await require_agent_lab_dispatch(
            self.conversation,
            self.submitted_request,
            agent_id=self.sub_agent_db_id,
            kind="sub_agent",
            parent_agent_id=self.parent_agent_db_id,
        )
        self.conversation_id = self.conversation.id
        # Phase-trace rows are opt-in: only when the request explicitly asks for them.
        self.persist_trace_phases = self.request.debug
        tag_span("conversation_id", self.conversation_id)

    async def _prepare_resources(self) -> None:
        # Serialize turns on an existing conversation. This endpoint persists
        # into the same conversation tables as chat, so without the guard two
        # concurrent submits with DIFFERENT message_ids to one conversation
        # both pass the per-turn request lock and stream two interleaved
        # assistant answers into the same thread. Regenerate supersedes the
        # previous turn through the shared preparation path. Origin-keyed
        # creators also serialize because unique-key races can converge on one
        # row; only non-origin fresh conversations skip this guard.
        if _request_needs_conversation_turn_serialization(
            self.request,
            is_new_conversation=self.is_new_conversation,
            origin_id=self.origin_id,
        ):
            await guard_conversation_turn_serialization(
                lifecycle=self.lifecycle,
                current_user=self.current_user,
                conversation_id=self.conversation_id,
                lock_ttl_sec=self.request_lock_ttl_sec,
            )

        # Direct runs have no accepted-event split, but use the same serialized snapshot contract as chat.
        await complete_tool_preflight_and_origin_sync(
            self.conversation,
            state=self.tool_preflight,
            tool_catalog=self.sub_agent,
            request=self.request,
            current_user=self.current_user,
            surface="direct_sub_agent",
            origin_sync_pending=self.origin_sync_pending,
            access_grants=self.access_grants,
            context_refs=self.context_refs,
            managed_access_grant_sources=_managed_access_grant_sources_for_request(self.request),
        )

        apply_agent_defaults(self.request, self.user_settings, self.sub_agent)

        if self.request.memory_policy is None:  # the agent defaults just resolved it; set_memory_policy raised the same
            raise TypeError("memory policy must be a MemoryPolicy")
        set_memory_policy(
            self.request.memory_policy, memory_enabled=self.user_settings["capabilities"]["memoryEnabled"]
        )
        self.allowed_kb_ids = await resolve_requested_agent_knowledge_base_scope(
            agent_db_id=getattr(self.sub_agent, "_db_agent_id", None),
            agent_name=self.sub_agent.name,
            requested_kb_ids=self.requested_kb_ids,
            current_user=self.current_user,
            http_request=self.http_request,
        )
        if self.allowed_kb_ids is not None:
            set_knowledge_bases(self.allowed_kb_ids)
        if self.request.skills is not None:
            set_skills(self.request.skills)
        if self.request.artifacts is not None:
            set_artifacts(self.request.artifacts)

        # Prime the streaming middleware's per-tenant artifact-type cache.
        await prime_tenant_artifact_types_best_effort(self.current_user.tenant_name)

    async def _admit_turn(self):
        self.root_call_id = build_call_id("subagent")
        self.lifecycle.runtime_call_id = self.root_call_id
        await ensure_runtime_call_id_available(self.lifecycle.runtime_call_id)
        self.direct_turn_token: asyncio.Event | None = None
        if self.request.durable_cancellation:
            self.lifecycle.execution_resources = contextlib.AsyncExitStack()
            self.direct_turn_token, client_admission = await _register_owned_chat_root(
                resources=self.lifecycle.execution_resources,
                request=self.request,
                current_user=self.current_user,
                conversation_id=self.conversation_id,
                root_call_id=self.lifecycle.runtime_call_id,
                agent_id=self.sub_agent_db_id,
            )
            assert client_admission is not None
            await begin_client_request_execution(client_admission)

        await _settle_regenerated_turn(
            self.request,
            conversation_id=self.conversation_id,
            is_new_conversation=self.is_new_conversation,
            current_user=self.current_user,
        )
        try:
            # Reuse actual input admission before run creation: a duplicate is
            # resolved by the existing accepted-response branch, before taking a lease.
            admitted_input = await admit_agent_chat_input(
                request=self.request,
                current_user=self.current_user,
                agent=self.sub_agent,
                conversation_id=self.conversation_id,
                message_id=self.message_id,
                root_call_id=self.lifecycle.runtime_call_id,
            )
            self.turn_lease = await adopt_direct_root(
                self.lifecycle,
                self.current_user,
                self.conversation_id,
                message_id=self.message_id,
                agent_id=self.sub_agent_db_id,
                stream=self.request.stream,
                origin_type=self.origin_type,
                client_call_id=self.request.call_id,
            )
            self._persisted_conversation_id = self.conversation_id
            if self.direct_turn_token is not None and self.direct_turn_token.is_set():
                raise OperationCancelled(self.lifecycle.runtime_call_id, cancellation_token=self.direct_turn_token)
            if not self.is_new_conversation:
                self.conversation = await reload_chat_conversation_for_turn(
                    self.conversation_id,
                    current_user=self.current_user,
                    agent_id=self.sub_agent_db_id,
                )
            self.prepared_run = await prepare_agent_chat_run(
                request=self.request,
                current_user=self.current_user,
                agent=self.sub_agent,
                request_agent_id=self.subagent_id,
                agent_db_id=self.sub_agent_db_id,
                user_settings=self.user_settings,
                allowed_kb_ids=self.allowed_kb_ids,
                conversation=self.conversation,
                conversation_id=self.conversation_id,
                prepared_active_goal=self.tool_preflight.prepared_active_goal,
                message_id=self.message_id,
                is_new_conversation=self.is_new_conversation,
                origin_type=self.origin_type,
                root_call_id=self.lifecycle.runtime_call_id,
                gather_label="direct_sub_agent",
                context_refs_failure_label="Direct sub-agent context reference resolution",
                log_label="direct sub-agent",
                admitted_input=admitted_input,
            )
        except HTTPException as exc:
            # Mirror the chat path: a duplicate-part retry that loses the DB
            # insert race replays the already-accepted turn's terminal payload
            # instead of surfacing a raw 409.
            if self.request.regenerate_after_user_part_id or not _is_duplicate_user_message_error(exc):
                raise
            existing_response = await existing_chat_response_payload(
                self.conversation_id,
                self.message_id,
                user_id=self.current_user.user_id,
            )
            if existing_response is None:
                raise
            if self.lifecycle.run_id is not None:
                await self.lifecycle.fail(status="cancelled", error_info=None)
            if self.lifecycle.execution_resources is not None:
                await self.lifecycle.execution_resources.aclose()
                self.lifecycle.execution_resources = None
            response = await _existing_chat_turn_response(
                existing_response=existing_response,
                stream=self.request.stream,
                lock_lease=self.lifecycle.lock_lease,
                sse_lease=self.lifecycle.take_sse_lease(),
            )
            self.lifecycle.hand_off()
            return response

    async def _dispatch(self):
        if self.tool_preflight.approval_policy_context is not None:
            self.prepared_run.request_context.tool_approval_policies = self.tool_preflight.approval_policy_context
        kwargs = build_runtime_kwargs(
            self.request,
            user_id=self.current_user.user_id,
            show_reasoning=self.user_settings["general"]["showReasoning"],
            # Pass through capability overrides so the
            # sub-agent body's overrides reach the runtime (mirrors chat).
            include_llm_overrides=True,
        )

        guardrail_execution_plan = await prepare_prompt_guardrails(
            tenant=self.current_user.tenant_name,
            user_id=self.current_user.user_id,
            agent_id=self.sub_agent_db_id,
            conversation_id=self.conversation_id,
            message_id=self.message_id,
            root_call_id=self.root_call_id,
            run_id=self.lifecycle.run_id,
            user_text=self.request.message,
            target_user_seq=self.prepared_run.initial_seq - 1,
            target_assistant_seq=self.prepared_run.initial_seq,
            model_policy_overlay=runtime_model_policy_overlay(self.current_user),
        )

        async def _run_direct_sub_agent() -> AsyncIterator[Any]:
            async for event in self.sub_agent.execute_as_tool(
                message=self.prepared_run.agent_input,
                stream=self.request.stream,
                verbose=self.request.verbose,
                call_id=self.lifecycle.runtime_call_id,
                root_call_id=self.lifecycle.runtime_call_id,
                cancellation_token=self.direct_turn_token,
                conversation_id=self.conversation_id,
                message_id=self.message_id,
                conversation_history=self.prepared_run.conversation_history,
                history_preloaded=True,
                initial_seq=self.prepared_run.initial_seq,
                seq_block_end=self.prepared_run.seq_block_end,
                user_turn_started_at=self.prepared_run.user_turn_started_at,
                persist_trace_phases=self.persist_trace_phases,
                request_context=self.prepared_run.request_context,
                guardrail_execution_plan=guardrail_execution_plan,
                prompt_background_job_scheduled=True,
                guardrail_run_id=self.lifecycle.run_id,
                guardrail_user_prompt=self.request.message,
                **kwargs,
            ):
                yield event

        async def _guarded_direct_sub_agent() -> AsyncIterator[Any]:
            async with execution_start_guard(
                parent_agent_id=self.parent_agent_db_id,
                child_agent_ids={self.sub_agent_db_id},
                expected_relationship_fingerprints=self.agent._active_sub_agent_fingerprints,
            ):
                async for event in _run_direct_sub_agent():
                    yield event

        event_generator = _guarded_direct_sub_agent()

        async def _build_direct_sub_agent_response(
            events: list[Any], _final_status: str, _error: dict[str, Any] | None
        ) -> dict[str, Any]:
            return {"events": events, "conversation_id": self.conversation_id, "message_id": self.message_id}

        return await execute_prepared_run(
            delivery=self.delivery,
            lifecycle=self.lifecycle,
            conversation_id=self.conversation_id,
            message_id=self.message_id,
            user_id=self.current_user.user_id,
            tenant_name=self.current_user.tenant_name,
            agent_id=getattr(self.sub_agent, "_db_agent_id", None),
            stream=self.request.stream,
            surface="direct_sub_agent",
            event_generator=_serialized_chat_run(
                conversation_id=self.conversation_id,
                event_generator=event_generator,
                turn_lease=self.turn_lease,
            ),
            schedule_memory=False,
            persist_error_on_failure=True,
            build_non_stream_response=_build_direct_sub_agent_response,
            detached_description=f"detached direct sub-agent execution {self.conversation_id}",
            include_trace_phases=self.request.debug,
        )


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
