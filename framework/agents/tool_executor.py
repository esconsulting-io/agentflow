# pyright: reportOptionalMemberAccess=false, reportAttributeAccessIssue=false
"""ToolExecutor — concurrent tool execution + event streaming for Agent."""

import asyncio
from collections.abc import AsyncGenerator, Awaitable, Callable
import contextlib
import dataclasses
from datetime import datetime
import json
import time
from typing import TYPE_CHECKING, Any, cast

from config.settings import DEFAULT_TOOL_TIMEOUT, settings
from framework import stored_tool_results
from framework.agents.foreground_continuations import foreground_join_is_eligible
from framework.agents.hydration_retention import evict_tool_results_for_compaction
from framework.agents.tool_dispatch import (
    SubAgentSetupPersistenceError,
    ToolExecutionPersistenceError,
    _cache_tool_result,
    _consume_runner_events,
    _dispatch_child_phase,
    _DispatchDescriptor,
    _exception_message,
    _execution_timeout_seconds,
    _incomplete_tool_result,
    _interrupted_tool_result,
    _is_well_formed_tool_call,
    _mark_failed_tool_llmobs_span,
    _normalize_terminal_tool_dispatch_outcome,
    _record_context_error,
    _request_part_type_for_dispatch,
    _response_part_type_for_dispatch,
    _RunnerConsumptionResult,
    _tool_call_function_name,
    _tool_persistence_output_data,
    _tool_request_extra_metadata,
    _tool_result_retrieval_source_or_none,
    _ToolCallBatch,
    _validate_parked_tool_batch,
    _validate_sub_agent_modified_arguments,
    _with_replay_stable_arguments,
)
from framework.agents.tool_progress_events import _has_declared_progress, _synthetic_progress_event
from framework.agents.tool_runners import ToolRunnersMixin
from framework.artifacts.child_drafts import ARTIFACT_PRIVATE_RESULT_METADATA_KEY
from framework.artifacts.result_preview import get_full_tool_result
from framework.cancellation import OperationCancelled, cancelled_outcome
from framework.catalog.agent_relationship_authority_service import (
    InactiveSubAgentRelationshipError,
    require_active_sub_agent_relationships,
)
from framework.catalog.agent_tool_assignment_service import require_active_agent_tools
from framework.catalog.execution_guard import execution_guard, execution_start_guard
from framework.citations.authority import response_source_hint, tool_source_hint
from framework.citations.egress import expand_citation_arguments
from framework.citations.keys import CITATION_SOURCE_HINT_KEY
from framework.context.message_roles import MessageRole
from framework.context.system_context import wrap_system_reminders
from framework.context.tool_context import (
    bind_client_capabilities_from_request_context,
    bind_resource_scopes_from_request_context,
    bind_tool_approval_policies_from_request_context,
    ensure_request_cache,
    get_auth_principal,
    get_user_id,
)
from framework.context.trace_tags import build_llmobs_context_tags
from framework.conversations.history_rebuilder import (
    REASONING_PROVENANCE_KEY,
    reasoning_artifact_for_message,
    serialize_tool_call_arguments,
)
from framework.database.connection import get_database
from framework.database.job_control import job_identity
from framework.database.job_control.root_turn_authority import check_current_root_turn
from framework.evals.dispatcher import require_eval_environment_tool_available
from framework.evals.tool_behavior import find_tool_mock
from framework.exceptions import ToolNotFoundError
from framework.execution.approval_dispatch import ApprovalDispatchParked
from framework.execution.delegation_events import DelegationParked
from framework.execution.recording import ExecutionService
from framework.execution.runtime_context import RuntimeContext
from framework.execution.scoped_runtime import (
    executable_is_enabled_by_runtime_decisions,
    runtime_resource_decisions,
)
from framework.execution.trace_phases import TracePhase, TracePhaseRecorder, queue_trace_phase_persistence
from framework.execution_contract import (
    CACHED_TOOL_RESULT_KEY,
    HANDLER_COMPLETE_EXECUTION_PART,
    TERMINAL_OUTCOME_EXECUTION_TIMEOUT,
    ExecutionType,
    build_execution_part_id,
)
from framework.installation.tool_runtime_policy import require_tool_runtime_enabled
from framework.llm.model_registry import normalize_supported_model_id
from framework.mcp_result_view import mcp_result_images
from framework.model_requests.message_metadata import TOOL_IMAGE_BLOCKS_KEY
from framework.model_requests.message_seq import SEQ_KEY, message_seq
from framework.models.call_overrides import LLMCallOverrides
from framework.models.events import USER_INTERACTION_WAIT_TERMINAL_EVENTS
from framework.models.executable import (
    Event,
    EventMetadata,
    EventType,
    ExecutionContext,
    adopt_owned_seq_block,
    ensure_owned_seq_capacity,
)
from framework.observability import runtime_events
from framework.observability.enhanced_logger import get_logger
from framework.observability.llmobs import (
    annotate_llmobs_span,
    mark_llmobs_span_error,
    resolve_ml_app,
    start_llmobs_span,
)
from framework.observability.tracing import start_span as _te_start_span
from framework.outbox.outbox_latency import record_outbox_enqueue_duration_metric
from framework.outbox_service import enqueue_outbox, enqueue_outbox_and_apply
from framework.security.redaction import redact_text
from framework.tools.executable_approval import (
    approval_terminal_event_from_event,
    handle_executable_approval_workflow,
)
from framework.tools.result_serialization import (
    fit_kb_document_result_to_context_window,
    kb_document_context_budget_unavailable,
    tool_result_to_json_string,
)
from framework.tools.result_summarizers import dataset_declaration
from framework.tools.retired import retired_tool_error
from framework.tools.runtime_context import ToolRuntimeSnapshot
from framework.tools.tool import TOOL_RUNTIME_VISIBILITY_DIRECT_ONLY
from framework.utils.datetime_utils import utc_now_aware
from framework.utils.db_session import session_scope

if TYPE_CHECKING:
    from framework.agents.conversation_memory import ConversationMemoryManager
    from framework.tools.runtime_context import ToolRuntimeContext
    from framework.tools.tool_manager import ToolManager

logger = get_logger()


def _drain_dispatch_phase_events(
    context: ExecutionContext,
    recorder: TracePhaseRecorder | None,
    phase_events: list[Event],
) -> list[Event]:
    """Return the phase events collected around one awaited block, inner first.

    Both lists are fully populated on the success and the failure path alike.
    """
    inner_events = list(recorder.events) if recorder is not None else []
    for event in inner_events:
        queue_trace_phase_persistence(context, event)
    return inner_events + phase_events


class ToolExecutor(ToolRunnersMixin):
    """Concurrent tool-call execution with event streaming, history updates,
    and DB persistence. Sub-agents are looked up via ``tool_manager`` by
    ``entry.role == ExecutionType.SUB_AGENT`` — no parallel registry.
    """

    def __init__(
        self,
        tool_manager: "ToolManager",
        memory_manager: "ConversationMemoryManager",
        agent_name: str,
        agent_id: str | None = None,
        sub_agent_parent_id: str | None = None,
        expected_tool_fingerprints: dict[str, str] | None = None,
        expected_sub_agent_fingerprints: dict[str, str] | None = None,
        agent_state_scope_key: str | None = None,
        allowed_tool_names: set[str] | None = None,
        own_assignment_agent_id: str | None = None,
        own_assignment_tool_names: frozenset[str] = frozenset(),
        own_tool_fingerprints: dict[str, str] | None = None,
        runtime_tool_fingerprints: dict[str, str] | None = None,
        inherited_tool_names: frozenset[str] | None = None,
    ):
        self.tool_manager = tool_manager
        self.memory_manager = memory_manager
        self.agent_name = agent_name
        # ``agent_id`` is the agent whose tool assignments are checked (a
        # tool-inheriting scoped sub-agent points it at its parent).
        # ``sub_agent_parent_id`` is the relationship parent id — always this
        # runtime's own DB id — so a
        # scoped agent dispatching its own children queries its own edges, not
        # its parent's.
        self.agent_id = agent_id
        self.sub_agent_parent_id = sub_agent_parent_id if sub_agent_parent_id is not None else agent_id
        self.expected_tool_fingerprints = expected_tool_fingerprints
        self.expected_sub_agent_fingerprints = expected_sub_agent_fingerprints
        self.agent_state_scope_key = agent_state_scope_key
        self.allowed_tool_names = allowed_tool_names
        self.inherited_tool_names = inherited_tool_names
        # A tool-inheriting worker's coordination assignments are checked against its own id.
        if own_assignment_tool_names and own_assignment_agent_id is None:
            raise ValueError("own_assignment_tool_names requires own_assignment_agent_id")
        self.own_assignment_agent_id = own_assignment_agent_id
        self.own_assignment_tool_names = own_assignment_tool_names
        self.own_tool_fingerprints = own_tool_fingerprints
        self.runtime_tool_fingerprints = runtime_tool_fingerprints

    @staticmethod
    def _require_sub_agent_id(tool_obj: Any, tool_name: str) -> str:
        """Resolve a sub-agent tool's DB id, failing closed when it has none."""
        child_id = getattr(tool_obj, "_db_agent_id", None) or getattr(tool_obj, "id", None)
        if child_id is None:
            raise RuntimeError(
                f"Sub-agent tool '{tool_name}' has no resolvable agent id; cannot revalidate its dispatch permission."
            )
        return str(child_id)

    def _unavailable_sub_agent_error(self, tool_name: str, unavailable_ids: frozenset[str]) -> ToolNotFoundError:
        """The tool result for a call to a child this agent may no longer delegate to."""
        available = sorted(
            sub_agent.name
            for sub_agent in self.tool_manager.iter_sub_agents()
            if self._require_sub_agent_id(sub_agent, sub_agent.name) not in unavailable_ids
            and (self.allowed_tool_names is None or sub_agent.name in self.allowed_tool_names)
        )
        return ToolNotFoundError(
            f"`{tool_name}` is not available from `{self.agent_name}`; available sub-agents: "
            f"{', '.join(f'`{name}`' for name in available) or 'none'}.",
            tool_name=tool_name,
        )

    def _tool_assignment_owner(self, tool_name: str) -> tuple[str | None, dict[str, str] | None]:
        """The agent whose active assignment authorizes ``tool_name``, and its expected fingerprints."""
        if tool_name in self.own_assignment_tool_names:
            return self.own_assignment_agent_id, self.own_tool_fingerprints
        return self.agent_id, self.expected_tool_fingerprints

    def _build_tool_execution_recheck(self, tool_name: str) -> "Callable[[], Awaitable[None]] | None":
        """Callback that revalidates one plain tool after an approval wait."""
        authorization_name = tool_name
        agent_id, expected = self._tool_assignment_owner(authorization_name)
        if agent_id is None:
            return None

        async def _recheck() -> None:
            db = await get_database()
            await require_active_agent_tools(
                db,
                agent_id,
                {authorization_name},
                expected,
                runtime_fingerprints=self.runtime_tool_fingerprints,
            )

        return _recheck

    def _build_sub_agent_execution_recheck(self, child_id: str) -> "Callable[[], Awaitable[None]] | None":
        """Callback that revalidates one sub-agent relationship after approval."""
        if self.sub_agent_parent_id is None:
            return None
        parent_id = self.sub_agent_parent_id
        expected = self.expected_sub_agent_fingerprints

        async def _recheck() -> None:
            db = await get_database()
            await require_active_sub_agent_relationships(db, parent_id, {child_id}, expected)

        return _recheck

    def _build_tool_execution_guard(self, tool_name: str, runtime: "ToolRuntimeContext") -> Any | None:
        """Build the guard Tool enters after its approval workflow returns."""
        authorization_name = tool_name
        agent_id, expected = self._tool_assignment_owner(authorization_name)
        if agent_id is None:
            return None
        return execution_guard(
            agent_id=agent_id,
            tool_names={authorization_name},
            expected_tool_fingerprints=expected,
            runtime_tool_fingerprints=self.runtime_tool_fingerprints,
            mcp_runtime=(
                runtime
                if tool_name in {"list_mcp_resources", "read_mcp_resource"}
                or getattr(self.tool_manager.get_tool(tool_name), "source", None) == "mcp_server"
                else None
            ),
        )

    def _build_sub_agent_execution_guard(self, child_id: str) -> Any | None:
        """Build the relationship-authority gate for child-agent start."""
        if self.sub_agent_parent_id is None:
            return None
        return execution_start_guard(
            parent_agent_id=self.sub_agent_parent_id,
            child_agent_ids={child_id},
            expected_relationship_fingerprints=self.expected_sub_agent_fingerprints,
        )

    def _resolve_tool_call_for_execution(
        self,
        *,
        tool_name: str,
    ) -> Any:
        # A retired name replays from stored history; answer it before the scope check so the model is told the
        # replacement call instead of "not available".
        if self.tool_manager.get_tool(tool_name) is None and (retired_error := retired_tool_error(tool_name)):
            raise retired_error
        if self.allowed_tool_names is not None and tool_name not in self.allowed_tool_names:
            raise ValueError(f"Tool '{tool_name}' is not available in this execution scope")

        tool_obj = self.tool_manager.get_tool(tool_name)
        if tool_obj is None:
            raise ValueError(f"Unknown tool or sub-agent: {tool_name}")
        if getattr(tool_obj, "runtime_visibility", "always") == TOOL_RUNTIME_VISIBILITY_DIRECT_ONLY:
            if retired_error := retired_tool_error(tool_name):
                raise retired_error
            raise ValueError(f"Tool '{tool_name}' is only available through direct tool execution")

        authorization_name = tool_name
        authorization_tool = self.tool_manager.get_tool(authorization_name)
        if not executable_is_enabled_by_runtime_decisions(
            runtime_resource_decisions(get_auth_principal()),
            executable=authorization_tool,
            resource_name=authorization_name,
        ):
            raise ValueError(f"Executable '{tool_name}' is not available in this execution scope")

        if tool_obj.role not in (ExecutionType.AGENT, ExecutionType.SUB_AGENT):
            require_tool_runtime_enabled(authorization_name)

        return tool_obj

    async def execute(
        self,
        tool_calls: list[dict[str, Any]],
        context: ExecutionContext,
        *,
        content: str = "",
        reasoning_content: str = "",
        thinking_blocks: list[dict[str, Any]] | None = None,
        reasoning_provenance: dict[str, Any] | None = None,
        reasoning_items: dict[str, Any] | None = None,
        params: LLMCallOverrides = LLMCallOverrides(),
        request_context: RuntimeContext | None = None,
        system_messages: list[dict[str, Any]] | None = None,
        runtime_context_messages: list[dict[str, Any]] | None = None,
        tools: list[dict[str, Any]] | None = None,
        response_reserve_tokens: int | None = None,
        trace_parent_call_id: str | None = None,
        turn_budget_checkpoint: dict[str, int | bool] | None = None,
    ) -> AsyncGenerator[Event, None]:
        """Execute ordered calls, overlapping qualified operations and coordination.

        ``trace_parent_call_id`` is the caller's open ``dispatch_tool_calls``
        trace phase. When set, the executor records its internal phases as
        children of it so a tool turn explains where its wall clock went; when
        ``None`` (direct callers, tests) no diagnostic rows are produced.
        """
        if not tool_calls:
            return

        ensure_request_cache()

        # Provider history requires one result for each advertised tool call. Keep only executable
        # calls in that sequence, and report rejected calls separately to the next model turn.
        well_formed: list[dict[str, Any]] = []
        for tool_call in tool_calls:
            if _is_well_formed_tool_call(tool_call):
                well_formed.append(tool_call)
                continue
            name = _tool_call_function_name(tool_call)
            malformed = ValueError(f"Dropped malformed tool call (id={tool_call.get('id')!r}, name={name!r})")
            runtime_events.log_tool_arguments_malformed(
                logger, self.agent_name, tool_call.get("id"), name, str(malformed)
            )
            _record_context_error(context, "ToolExecutor.malformed_tool_call", malformed)
        if rejected := len(tool_calls) - len(well_formed):
            context.conversation_history.append(
                {
                    "role": MessageRole.USER,
                    "content": wrap_system_reminders(
                        f"{rejected} tool call(s) were not executed because the call ID or function name was missing. "
                        "Use the tool results to identify completed calls. Retry only missing actions still needed."
                    ),
                }
            )
        tool_calls = well_formed
        if not tool_calls:
            return

        # Cached Agent objects are construction accelerators, never execution
        # permission. Recheck the whole plain-tool batch against the active DB
        # assignment snapshot immediately before creating any runners. Plain
        # tools validate assignment/config identity; sub-agents validate the
        # active parent-child relationship.
        requested_tool_names: set[str] = set()
        requested_sub_agent_ids: set[str] = set()
        for tool_call in tool_calls:
            name = _tool_call_function_name(tool_call)
            if name is None:
                continue
            tool_obj = self.tool_manager.get_tool(name)
            if tool_obj is None:
                # Unknown tool names are left for the dispatch loop, which fails
                # them with tool-not-found; there is no assignment to recheck.
                continue
            if tool_obj.role == ExecutionType.SUB_AGENT:
                requested_sub_agent_ids.add(self._require_sub_agent_id(tool_obj, name))
            else:
                requested_tool_names.add(tool_obj.name)

        # At most two owners (the inherited scope and this worker's own
        # background-only assignments), checked in one session.
        tool_names_by_owner: dict[str, tuple[set[str], dict[str, str] | None]] = {}
        for requested_name in sorted(requested_tool_names):
            owner_id, owner_fingerprints = self._tool_assignment_owner(requested_name)
            if owner_id is not None:
                tool_names_by_owner.setdefault(owner_id, (set(), owner_fingerprints))[0].add(requested_name)
        recheck_tools = bool(tool_names_by_owner)
        relationship_parent_id = self.sub_agent_parent_id if requested_sub_agent_ids else None
        unavailable_sub_agent_ids: frozenset[str] = frozenset()
        if recheck_tools or relationship_parent_id is not None:
            # A DB round trip that every tool in the batch waits behind, on the
            # deliberately small per-tenant pool. It is the serial head of the
            # dispatch phase, so time spent here is not time spent in any tool.
            authorization_events: list[Event] = []
            async with _dispatch_child_phase(
                context=context,
                parent_call_id=trace_parent_call_id,
                emit=authorization_events.append,
                name="authorize_tool_batch",
                label="Authorize tool batch",
                input_data={
                    "tool_names": sorted(requested_tool_names),
                    "sub_agent_ids": sorted(requested_sub_agent_ids),
                },
            ):
                db = await get_database()
                async with session_scope(db, None) as recheck_session:
                    for owner_id, (owner_tool_names, owner_fingerprints) in tool_names_by_owner.items():
                        await require_active_agent_tools(
                            db,
                            owner_id,
                            owner_tool_names,
                            owner_fingerprints,
                            session=recheck_session,
                            runtime_fingerprints=self.runtime_tool_fingerprints,
                        )
                    if relationship_parent_id is not None:
                        try:
                            await require_active_sub_agent_relationships(
                                db,
                                relationship_parent_id,
                                requested_sub_agent_ids,
                                self.expected_sub_agent_fingerprints,
                                session=recheck_session,
                            )
                        except InactiveSubAgentRelationshipError as exc:
                            # Calling a child this agent may no longer delegate to is a bad call, not a broken
                            # run: each such call fails as its own tool result and the rest of the batch runs.
                            unavailable_sub_agent_ids = frozenset(exc.child_ids)
            for authorization_event in authorization_events:
                yield authorization_event

        turn_params = dataclasses.replace(
            params,
            model=(
                normalize_supported_model_id(params.model, field_name="model override")
                if params.model is not None
                else None
            ),
        )
        bind_client_capabilities_from_request_context(request_context)
        bind_resource_scopes_from_request_context(request_context)
        bind_tool_approval_policies_from_request_context(request_context)

        tool_calls = [
            _with_replay_stable_arguments(
                tool_call,
                sub_agent_args_schema=self._sub_agent_args_schema(tool_call["function"]["name"]),
            )
            for tool_call in tool_calls
        ]
        # The turn's reasoning artifact (signed ``thinking_blocks``, encrypted
        # ``reasoning_items`` or per-call Gemini thought signatures) replays
        # verbatim to the model and provider account named by its provenance.
        # ``reasoning_content`` is the readable text; only plaintext-reasoning
        # models receive it back.
        assistant_msg: dict[str, Any] = {
            "role": MessageRole.ASSISTANT,
            "tool_calls": tool_calls,
        }
        if content and content.strip():
            assistant_msg["content"] = content
        if reasoning_content:
            assistant_msg["reasoning_content"] = reasoning_content
        if thinking_blocks:
            assistant_msg["thinking_blocks"] = thinking_blocks
        if reasoning_items:
            assistant_msg["reasoning_items"] = reasoning_items
        if reasoning_provenance is not None:
            assistant_msg[REASONING_PROVENANCE_KEY] = reasoning_provenance
        turn_reasoning_artifact = reasoning_artifact_for_message(assistant_msg)
        turn_reasoning_anchor_call_id = tool_calls[0].get("id") if turn_reasoning_artifact is not None else None
        if context.citation_invocation is not None:
            assistant_msg[CITATION_SOURCE_HINT_KEY] = response_source_hint(context.citation_invocation.authority)
        assistant_tool_turn_index = len(context.conversation_history)
        self._append_history_message(context, assistant_msg)

        # At most one missing-result terminal per admitted call. Keep these
        # outside the bounded progress queue so shielded teardown never blocks.
        deferred_terminals: list[Event] = []
        admitted_call_ids = {call["id"] for call in tool_calls}
        batch = _ToolCallBatch(
            context=context,
            event_queue=asyncio.Queue(maxsize=200),
            tool_results={},
            tool_request_part_seqs={},
            tool_response_part_seqs={},
            history_cutoff_seq=context.seq_counter,
            assistant_tool_turn_index=assistant_tool_turn_index,
            completed_count=0,
            expected_tools=len(tool_calls),
            params=turn_params,
            request_context=request_context,
            turn_reasoning_artifact=turn_reasoning_artifact,
            turn_reasoning_anchor_call_id=turn_reasoning_anchor_call_id,
            citation_invocation=context.citation_invocation,
            trace_parent_call_id=trace_parent_call_id,
            unavailable_sub_agent_ids=unavailable_sub_agent_ids,
            turn_budget_checkpoint=turn_budget_checkpoint,
        )

        spawned_tasks: list[asyncio.Task[Any]] = []
        dispatch_finalize_phase: TracePhase | None = None
        dispatch_finalize_end: Event | None = None
        dispatch_finalize_error: BaseException | None = None
        _te_dispatch_cm = _te_start_span(
            "tool_executor.dispatch",
            resource=f"{len(tool_calls)}_tools",
            tags={"concurrent_calls": len(tool_calls), "agent.name": self.agent_name},
        )
        _te_dispatch_span = _te_dispatch_cm.__enter__()
        try:
            # Shared root/tenant admission owns actual operations. Coordination
            # waits must not hold an outer batch permit needed by their children.

            async def _mark_tool_task_complete() -> bool:
                nonlocal dispatch_finalize_phase
                batch.completed_count += 1
                if batch.completed_count == batch.expected_tools and batch.trace_parent_call_id is not None:
                    dispatch_finalize_phase = TracePhase.start(
                        context,
                        "finalize_tool_dispatch",
                        "Finalize tool dispatch",
                        parent_call_id=batch.trace_parent_call_id,
                        input_data={"tool_call_count": batch.expected_tools},
                    )
                    _enqueue_event_nowait(dispatch_finalize_phase.start_event())
                return batch.completed_count == batch.expected_tools

            async def _record_missing_tool_result(call: dict[str, Any]) -> None:
                tool_call_id = call.get("id")
                if not isinstance(tool_call_id, str) or not tool_call_id.strip():
                    return
                if batch.parked is not None or tool_call_id in batch.tool_results:
                    return

                token = context.cancellation_token
                request_cancelled = token is not None and token.is_set()
                tool_name = _tool_call_function_name(call)
                result = (
                    _interrupted_tool_result(cancelled_outcome(token))
                    if token is not None and request_cancelled
                    else _incomplete_tool_result(tool_name)
                )
                batch.tool_results[tool_call_id] = {
                    "tool_name": tool_name,
                    "result": result,
                    "success": request_cancelled and result["status"] == "cancelled",
                    "retrieval_source": _response_part_type_for_dispatch(False),
                }
                if request_cancelled:
                    _enqueue_event_nowait(
                        Event.end(
                            call_id=tool_call_id,
                            result=result,
                            parent_call_id=context.call_id,
                            root_call_id=context.root_call_id,
                            metadata=(context.metadata or EventMetadata(content_type="json"))
                            .with_content_type("json")
                            .with_terminal_outcome(result["terminal_outcome"], execution_status=result["status"]),
                            seq=context.next_seq(),
                        )
                    )
                    return
                _enqueue_event_nowait(
                    Event.error(
                        call_id=tool_call_id,
                        error_message=result["error_message"],
                        error_type=result["error_type"],
                        parent_call_id=context.call_id,
                        root_call_id=context.root_call_id,
                        metadata=context.metadata,
                        seq=context.next_seq(),
                    )
                )

            def _enqueue_event_nowait(event: Event) -> None:
                try:
                    batch.event_queue.put_nowait(event)
                except asyncio.QueueFull:
                    if event.call_id in admitted_call_ids and event.type in (EventType.END, EventType.ERROR):
                        deferred_terminals.append(event)
                    # Trace phases are persisted separately and may lose live
                    # visibility; a tool terminal must still reach its client.

            async def _run_tool_task(call: dict[str, Any], dependencies: tuple[asyncio.Task[Any], ...] = ()) -> None:
                tool_task_phase = None
                try:
                    await ensure_owned_seq_capacity(context)
                    if trace_parent_call_id is not None:
                        tool_task_phase = TracePhase.start(
                            context,
                            "run_tool_task",
                            "Run tool task",
                            parent_call_id=trace_parent_call_id,
                            input_data={"tool_call_id": call.get("id")},
                        )
                        _enqueue_event_nowait(tool_task_phase.start_event())
                    if dependencies:
                        # Cancelling a queued call must not cancel the operation
                        # it depends on. Every admitted call still finalizes below.
                        await asyncio.shield(asyncio.gather(*dependencies, return_exceptions=True))
                    if batch.parked is not None:
                        return
                    await self._run_single_tool(call, batch)
                except BaseException as exc:  # noqa: BLE001 — cancellation still finalizes each admitted call
                    if isinstance(exc, (asyncio.CancelledError, GeneratorExit)):
                        raise
                    if isinstance(exc, Exception):
                        _record_context_error(context, "ToolExecutor._run_tool_task", exc)
                        return
                    raise
                finally:
                    # Shield so a force-cancel (timeout/cancel abort calls
                    # ``task.cancel()``) cannot re-raise out of the first await and
                    # skip the terminal-result + completion bookkeeping — that would
                    # leave the assistant tool_calls message without a matching
                    # tool-result and wedge the next LLM turn.
                    try:
                        await asyncio.shield(_finalize_tool_task(call, tool_task_phase))
                    except BaseException as exc:  # noqa: BLE001 — preserve control-exception propagation
                        if isinstance(exc, (asyncio.CancelledError, GeneratorExit)):
                            raise
                        _record_context_error(context, "ToolExecutor._finalize_tool_task", exc)

            async def _finalize_tool_task(call: dict[str, Any], tool_task_phase: TracePhase | None) -> None:
                all_tasks_complete = False
                task_error: BaseException | None = None
                try:
                    await _record_missing_tool_result(call)
                    all_tasks_complete = await _mark_tool_task_complete()
                except BaseException as exc:
                    task_error = exc
                    all_tasks_complete = batch.completed_count == batch.expected_tools
                    raise
                finally:
                    if tool_task_phase is not None:
                        await ensure_owned_seq_capacity(context)
                        tool_task_end = tool_task_phase.end_event(
                            context,
                            result={"tool_call_id": call.get("id")},
                            success=task_error is None,
                            error_type=type(task_error).__name__ if task_error else None,
                            error_message=str(task_error) if task_error else None,
                        )
                        _enqueue_event_nowait(tool_task_end)
                        queue_trace_phase_persistence(context, tool_task_end)
                    if all_tasks_complete:
                        # Best-effort, non-blocking: under the shielded finalize a
                        # blocking put on a full queue would stall teardown. The drain
                        # loop also observes completed_count after draining queued
                        # events, so a dropped sentinel cannot wedge completion.
                        with contextlib.suppress(asyncio.QueueFull):
                            batch.event_queue.put_nowait(None)

            barrier: asyncio.Task[Any] | None = None
            parallel_group: list[asyncio.Task[Any]] = []
            for tool_call in tool_calls:
                mode = self._tool_dispatch_order(tool_call)
                dependencies: tuple[asyncio.Task[Any], ...] = ()
                if mode == "serial" and parallel_group:
                    dependencies = tuple(parallel_group)
                elif mode != "coordination" and barrier is not None:
                    dependencies = (barrier,)
                task = asyncio.create_task(_run_tool_task(tool_call, dependencies))
                spawned_tasks.append(task)
                if mode == "serial":
                    barrier = task
                    parallel_group = []
                elif mode == "parallel":
                    parallel_group.append(task)

            max_tool_timeout = float(DEFAULT_TOOL_TIMEOUT)
            for tool_call in tool_calls:
                name = _tool_call_function_name(tool_call)
                if not name:
                    continue
                # The assistant tool_calls message and the runner tasks already
                # exist here, so a manager lookup error must not escape execute()
                # before tool results are reconstructed (that would leave an
                # assistant tool_calls turn with no results and 400 the next LLM
                # request). Degrade to the default timeout for this tool instead.
                resolved_name = name
                tool_obj = None
                with contextlib.suppress(Exception):
                    resolved_name = self.tool_manager.resolve_tool_name(name)
                    tool_obj = self.tool_manager.get_tool(resolved_name)
                max_tool_timeout = max(
                    max_tool_timeout,
                    _execution_timeout_seconds(self.tool_manager, resolved_name, tool_obj, float(DEFAULT_TOOL_TIMEOUT)),
                )
            queue_drain_timeout = max_tool_timeout + 60
            abort = False
            pending_user_interactions: set[str] = set()
            # A full queue can drop the best-effort completion sentinel. Once
            # every task has finalized, drain the queued events and finish
            # without waiting for a sentinel that can no longer arrive.
            while batch.completed_count < batch.expected_tools or not batch.event_queue.empty():
                try:
                    drain_timeout = None if pending_user_interactions else queue_drain_timeout
                    event = await asyncio.wait_for(batch.event_queue.get(), timeout=drain_timeout)
                except asyncio.TimeoutError:
                    runtime_events.log_tool_event_queue_drain_timeout(
                        logger, queue_drain_timeout, batch.expected_tools, batch.completed_count
                    )
                    abort = True
                    break
                if event is None:
                    break
                if event.starts_user_interaction_wait:
                    pending_user_interactions.add(event.interaction_id)
                elif event.type in USER_INTERACTION_WAIT_TERMINAL_EVENTS:
                    pending_user_interactions.discard(event.interaction_id)
                yield event
                if context.cancellation_token and context.cancellation_token.is_set():
                    abort = True
                    break

            # On abort (timeout/cancel) cancel running tool tasks, drain
            # their late events (error events from tool except/finally),
            # then flush so every assistant tool_calls message has a
            # matching tool-result message before the next turn.
            if abort:
                for task in spawned_tasks:
                    if not task.done():
                        task.cancel()
                # Drain the queue *concurrently* with the cancellation gather. A
                # task blocked on a full ``maxsize=200`` queue ``put`` would lose
                # its terminal event if we cancelled-and-gathered without a
                # consumer: ``task.cancel()`` interrupts the pending put before the
                # event lands. Keep consuming so those puts complete (and forward
                # their events) while the tasks unwind, all under the bounded 5s
                # budget so a genuinely hung task can't wedge teardown.
                unwind = asyncio.ensure_future(asyncio.gather(*spawned_tasks, return_exceptions=True))
                unwind_deadline = asyncio.get_running_loop().time() + 5.0
                while True:
                    remaining = unwind_deadline - asyncio.get_running_loop().time()
                    if remaining <= 0:
                        break
                    try:
                        drained = await asyncio.wait_for(batch.event_queue.get(), timeout=min(0.05, remaining))
                    except asyncio.TimeoutError:
                        if unwind.done():
                            break
                        continue
                    if drained is not None:
                        yield drained
                if not unwind.done():
                    unwind.cancel()
                    with contextlib.suppress(asyncio.CancelledError, Exception):
                        await unwind
                    runtime_events.log_tool_abort_drain_timeout(logger)
                token = context.cancellation_token
                request_cancelled = token is not None and token.is_set()
                for tool_call in tool_calls:
                    # ``tool_calls`` is the filtered well-formed set, so every
                    # ``id`` is a non-empty string.
                    tool_call_id = tool_call["id"]
                    if tool_call_id in batch.tool_results:
                        continue
                    tool_name = _tool_call_function_name(tool_call)
                    result = (
                        _interrupted_tool_result(cancelled_outcome(token))
                        if token is not None and request_cancelled
                        else _incomplete_tool_result(tool_name)
                    )
                    batch.tool_results[tool_call_id] = {
                        "tool_name": tool_name,
                        "result": result,
                        "success": request_cancelled and result["status"] == "cancelled",
                        "retrieval_source": _response_part_type_for_dispatch(False),
                    }
                while not batch.event_queue.empty():
                    trailing = batch.event_queue.get_nowait()
                    if trailing is not None:
                        yield trailing
            for terminal in deferred_terminals:
                yield terminal
        except BaseException as exc:
            dispatch_finalize_error = exc
            raise
        finally:
            for t in spawned_tasks:
                if not t.done():
                    t.cancel()
            try:
                _te_dispatch_span.set_tag("tools.completed", batch.completed_count)
                _te_dispatch_cm.__exit__(None, None, None)
            except (ValueError, TypeError, RuntimeError):
                pass
            if dispatch_finalize_phase is not None:
                dispatch_finalize_end = dispatch_finalize_phase.end_event(
                    context,
                    result={"tool_call_count": batch.expected_tools},
                    success=dispatch_finalize_error is None,
                    error_type=type(dispatch_finalize_error).__name__ if dispatch_finalize_error else None,
                    error_message=str(dispatch_finalize_error) if dispatch_finalize_error else None,
                )
                dispatch_finalize_phase = None
                queue_trace_phase_persistence(context, dispatch_finalize_end)

        # The queue sentinel means every tool task has finished. Teardown of the
        # queue and the dispatch span still runs before history reconstruction,
        # so keep that serial seam out of the untraced runtime bucket.
        if dispatch_finalize_end is not None:
            yield dispatch_finalize_end
        # A tool call whose rows were not recorded would vanish from the timeline, the trace, and every later
        # history rebuild while its result still reached the model, so the turn fails instead of answering.
        if batch.persistence_error is not None:
            raise batch.persistence_error
        if batch.parked is not None:
            raise batch.parked

        if context.conversation_id and batch.observed_seqs and max(batch.observed_seqs) >= context.seq_counter:
            await adopt_owned_seq_block(context)
        context.observed_part_seqs.update(batch.observed_seqs)

        # Rebuild the tool-result history before the memory manager compacts it.
        # This is serial work after the concurrent tools complete, so it must not
        # be included in any tool's own duration.
        history_rebuild_phase_events: list[Event] = []
        try:
            async with _dispatch_child_phase(
                context=context,
                parent_call_id=trace_parent_call_id,
                emit=history_rebuild_phase_events.append,
                name="rebuild_tool_result_history",
                label="Rebuild tool-result history",
                input_data={"tool_call_count": len(tool_calls)},
            ) as history_rebuild_span:
                # Update conversation history with tool results
                def _tool_history_seq(tool_call_id: str) -> int | None:
                    if tool_call_id in batch.tool_response_part_seqs:
                        return batch.tool_response_part_seqs[tool_call_id]
                    return batch.tool_request_part_seqs.get(tool_call_id)

                def _sort_key(call: dict[str, Any]) -> tuple[int, str]:
                    cid = call["id"]
                    seq = _tool_history_seq(cid)
                    return (seq if seq is not None else 0, cid)

                # ``tool_calls`` is the filtered well-formed set: every entry has a
                # non-empty string ``id``, so each appended ``tool`` result row matches
                # a ``tool_calls`` entry on the assistant message built above.
                for tool_call in sorted(tool_calls, key=_sort_key):
                    tool_call_id = tool_call["id"]
                    result = batch.tool_results.get(tool_call_id)
                    if result:
                        llm_result = result["result"]
                        tool_name = result.get("tool_name")
                        cached = result.get("cached_summary")
                        retrieval_source = _tool_result_retrieval_source_or_none(tool_call_id, result)
                        # Live retrieval intentionally does not wait for the async outbox
                        # apply. The response write is already durably queued; if the next
                        # model round-trip wins the race, get_cached_result raises the
                        # documented retryable ToolResultNotReady error.
                        history_result = cached if cached is not None else llm_result
                        if retrieval_source == _response_part_type_for_dispatch(True):
                            history_result = stored_tool_results.sub_agent_result_for_parent(history_result)
                        active_model = batch.params.model or context.active_model
                        is_success = result["success"]
                        is_kb_document_result = tool_name == "read_kb_document" and is_success
                        if is_kb_document_result and isinstance(history_result, str) and active_model:
                            try:
                                request_messages = list(context.conversation_history)
                                request_messages.extend(system_messages or [])
                                request_messages.extend(runtime_context_messages or [])
                                if tools:
                                    request_messages.append(
                                        {
                                            "role": MessageRole.SYSTEM,
                                            "content": json.dumps(tools, ensure_ascii=False),
                                        }
                                    )
                                occupied_context_tokens = await self.memory_manager.count_history_tokens(
                                    request_messages, model=active_model
                                )
                            except Exception as exc:  # noqa: BLE001 - return a compact error instead of unmeasured source text
                                logger.warning(
                                    f"KB document context budget unavailable ({type(exc).__name__})",
                                    event="tool.kb_context.budget_unavailable",
                                    data={"error_type": type(exc).__name__},
                                    exc_info=True,
                                )
                                history_result = kb_document_context_budget_unavailable()
                            else:
                                history_result = await asyncio.to_thread(
                                    fit_kb_document_result_to_context_window,
                                    history_result,
                                    model=active_model,
                                    occupied_context_tokens=occupied_context_tokens,
                                    response_reserve_tokens=response_reserve_tokens,
                                )
                        content_for_history = tool_result_to_json_string(
                            history_result,
                            tool_name=tool_name,
                            tool_call_id=tool_call_id,
                            error_result=not result.get("success", True),
                            retrieval_source=retrieval_source,
                            retrieval_view="summary" if cached is not None else "result",
                        )
                        history_message: dict[str, Any] = {
                            "role": MessageRole.TOOL,
                            "tool_call_id": tool_call_id,
                            "name": result["tool_name"],
                            "content": content_for_history,
                        }

                        image_blocks = (
                            mcp_result_images(
                                result.get("result"), tool_call_id=tool_call_id, tool_name=result.get("tool_name")
                            )
                            if result.get("success", True)
                            else []
                        )
                        if image_blocks:
                            history_message[TOOL_IMAGE_BLOCKS_KEY] = image_blocks
                        if isinstance(cached, dict) and cached:
                            history_message[CACHED_TOOL_RESULT_KEY] = cached
                        if result.get("success", True) and context.conversation_id:
                            citation_source = tool_source_hint(
                                result.get("result"),
                                tool_name=tool_name,
                                conversation_id=context.conversation_id,
                                source_call_id=tool_call_id,
                            )
                            if citation_source is not None:
                                history_message[CITATION_SOURCE_HINT_KEY] = citation_source
                        self._append_history_message(
                            context,
                            history_message,
                            seq=_tool_history_seq(tool_call_id),
                        )

                # The assistant tool-call turn was appended before any tool ran, so its
                # source seq (the earliest persisted tool_request row) is only known
                # now. Stamp it on the message itself when it lacks one.
                if (
                    batch.tool_request_part_seqs
                    and 0 <= assistant_tool_turn_index < len(context.conversation_history)
                    and message_seq(context.conversation_history[assistant_tool_turn_index]) is None
                ):
                    context.conversation_history[assistant_tool_turn_index] = {
                        **context.conversation_history[assistant_tool_turn_index],
                        SEQ_KEY: min(batch.tool_request_part_seqs.values()),
                    }

                history_rebuild_span.result["tool_result_count"] = len(batch.tool_results)
        except (Exception, asyncio.CancelledError):
            for trace_event in history_rebuild_phase_events:
                queue_trace_phase_persistence(context, trace_event)
                yield trace_event
            raise
        for trace_event in history_rebuild_phase_events:
            queue_trace_phase_persistence(context, trace_event)
            yield trace_event

        if context.cancellation_token and context.cancellation_token.is_set():
            return

        # A batch of stale tool results may be evicted here; compaction itself
        # happens only in the pre-request context check before the next model call.
        is_sub_agent = bool(context.parent_call_id)
        checkpoint_scope_key = self.agent_state_scope_key if is_sub_agent else None
        history_model = batch.params.model or context.active_model
        if (
            history_model is not None
            and context.conversation_id is not None
            and (not is_sub_agent or checkpoint_scope_key is not None)
        ):
            eviction = await evict_tool_results_for_compaction(
                context.conversation_history or [],
                conversation_id=context.conversation_id,
                scope_key=checkpoint_scope_key,
                model=history_model,
                memory_manager=self.memory_manager,
                compaction_forced=False,
            )
            if eviction is not None:
                context.note_history_rewrite("eviction", eviction.removed_tokens)

    @staticmethod
    def _append_history_message(
        context: ExecutionContext,
        message: dict[str, Any],
        *,
        seq: int | None = None,
    ) -> None:
        if seq is not None:
            message[SEQ_KEY] = seq
        context.conversation_history.append(message)

    async def _run_single_tool(
        self,
        tool_call: dict[str, Any],
        batch: _ToolCallBatch,
    ) -> None:
        """Execute a single tool call, emitting events to ``batch.event_queue``."""
        check_current_root_turn()
        context = batch.context
        raw_tool_name = (tool_call.get("function") or {}).get("name")
        raw_tool_call_id = tool_call.get("id")
        tool_name = raw_tool_name if isinstance(raw_tool_name, str) and raw_tool_name.strip() else None
        tool_call_id = raw_tool_call_id if isinstance(raw_tool_call_id, str) and raw_tool_call_id.strip() else None
        raw_args = (tool_call.get("function") or {}).get("arguments", "")
        tool_args: dict[str, Any] = {}
        final_result: Any = None
        runner = None
        runner_start_phase: TracePhase | None = None
        tool_result_finalize_phase: TracePhase | None = None
        tool_obj: Any = None
        is_sub_agent = False
        display_metadata: dict[str, Any] | None = None
        tool_request_seq: int | None = None
        terminal_part_seq: int | None = None
        cached_summary: dict | None = None
        tool_blocking: bool = True
        tool_start_time = time.perf_counter()
        tool_llmobs_handle = None
        tool_llmobs_tags: dict[str, str] = {}
        terminal_outcome: str | None = None
        execution_part_started = False
        _start_part_coro = None
        sub_agent_setup_task: asyncio.Task[tuple[bool, list[tuple[str, BaseException]]]] | None = None
        terminal_error_emitted = False
        terminal_event_seen = False
        terminal_end_seen = False
        terminal_error_seen = False
        effective_approval = None
        runner_consumption_result: _RunnerConsumptionResult | None = None
        tool_result_ready_time: float | None = None
        result_cache_duration_ms: int | None = None
        execution_started_at: datetime | None = None
        emit_synthetic_terminal_progress = False

        async def _emit_terminal_error_once(event: Event) -> None:
            # A single call_id must yield at most one terminal ERROR. Both the
            # ``except Exception`` handler and the outbox-failure path (reached via
            # the ``finally`` after that same handler) can fire for one tool, which
            # would otherwise strand the client with two competing terminals.
            nonlocal terminal_error_emitted
            if terminal_error_emitted:
                return
            terminal_error_emitted = True
            await batch.event_queue.put(event)

        def _record_batch_persistence_error(operation: str, exc: BaseException) -> ToolExecutionPersistenceError:
            error = ToolExecutionPersistenceError(tool_call_id or context.call_id, operation)
            error.__cause__ = exc
            if batch.persistence_error is None:
                batch.persistence_error = error
            return error

        async def _await_sub_agent_setup(*, raise_on_error: bool = False) -> None:
            nonlocal execution_part_started, _start_part_coro, sub_agent_setup_task
            if sub_agent_setup_task is None:
                return
            setup_errors: list[tuple[str, BaseException]] = []
            try:
                setup_start_ok, setup_errors = await sub_agent_setup_task
                execution_part_started = execution_part_started or setup_start_ok
                for operation, error in setup_errors:
                    _record_context_error(context, operation, error)
            except Exception as e:  # noqa: BLE001 — setup writes must not wedge queue finalization
                logger.warning("Sub-agent deferred DB setup failed", event="tool.sub_agent_setup_failed", exc_info=True)
                _record_context_error(context, "sub-agent deferred DB setup", e)
                setup_errors = [("sub-agent deferred DB setup", e)]
            finally:
                sub_agent_setup_task = None
                _start_part_coro = None
            if setup_errors:
                _record_batch_persistence_error(setup_errors[0][0], setup_errors[0][1])
            if setup_errors and raise_on_error:
                raise SubAgentSetupPersistenceError([operation for operation, _error in setup_errors]) from (
                    setup_errors[0][1]
                )

        async def _handle_sub_agent_approval_if_needed(tool_name: str, tool_call_id: str) -> Event | None:
            if not (is_sub_agent and tool_obj is not None and effective_approval and effective_approval.enabled):
                return None
            async for approval_event in handle_executable_approval_workflow(
                tool_id=getattr(tool_obj, "id", tool_name),
                tool_name=tool_name,
                arguments=tool_args,
                description=getattr(tool_obj, "description", None),
                approval_config=effective_approval,
                context=context,
                agent_name=self.agent_name,
                interactive=ToolRuntimeSnapshot.from_request_context(batch.request_context).client.interactive,
                display_metadata=display_metadata,
                validate_modified_arguments=lambda updated: _validate_sub_agent_modified_arguments(
                    tool_obj,
                    tool_name,
                    updated,
                ),
                on_approved=self._build_sub_agent_execution_recheck(self._require_sub_agent_id(tool_obj, tool_name)),
                call_id=tool_call_id,
                parent_call_id=context.call_id,
                root_call_id=context.root_call_id,
                unattended=batch.request_context is not None and batch.request_context.automated,
            ):
                if context.conversation_id:
                    self._persist_foreground_interaction(approval_event, context)
                await batch.event_queue.put(approval_event)
                terminal_event = approval_terminal_event_from_event(
                    approval_event,
                    call_id=tool_call_id,
                    parent_call_id=context.call_id,
                    root_call_id=context.root_call_id,
                    metadata=context.metadata,
                    seq=context.next_seq(),
                )
                if terminal_event is not None:
                    return terminal_event
            return None

        async def _await_tool_start(*, raise_on_error: bool = False) -> None:
            nonlocal execution_part_started, _start_part_coro
            if _start_part_coro is None:
                return
            try:
                await _start_part_coro
                execution_part_started = True
            except Exception as e:  # noqa: BLE001 — raised here or by the batch once every task settles
                _record_context_error(context, "ExecutionService.start_execution_part", e)
                error = _record_batch_persistence_error("ExecutionService.start_execution_part", e)
                if raise_on_error:
                    raise error from e
            finally:
                _start_part_coro = None

        def _emit_trace_phase(event: Event) -> None:
            with contextlib.suppress(asyncio.QueueFull):
                batch.event_queue.put_nowait(event)
            if event.type == EventType.END:
                queue_trace_phase_persistence(context, event)

        def _start_tool_result_finalize_phase() -> None:
            nonlocal tool_result_finalize_phase
            if (
                batch.trace_parent_call_id is None
                or tool_result_finalize_phase is not None
                or tool_result_ready_time is None
            ):
                return
            tool_result_finalize_phase = TracePhase.start(
                context,
                "finalize_tool_result",
                "Finalize tool result",
                parent_call_id=tool_call_id,
                input_data={"tool_name": tool_name, "tool_call_id": tool_call_id},
            )
            _emit_trace_phase(tool_result_finalize_phase.start_event())

        async def _record_interrupted_tool_result(outcome: str) -> None:
            nonlocal final_result, terminal_end_seen, terminal_event_seen, terminal_outcome, terminal_part_seq

            already_emitted_terminal = terminal_event_seen or (
                runner_consumption_result is not None and runner_consumption_result.terminal_event_seen
            )
            if already_emitted_terminal:
                return
            safe_call_id = tool_call_id or context.call_id
            terminal_outcome = outcome
            final_result = _interrupted_tool_result(outcome)
            terminal_event_seen = True
            terminal_end_seen = True
            terminal_part_seq = context.next_seq()
            await batch.event_queue.put(
                Event.end(
                    call_id=safe_call_id,
                    result=final_result,
                    parent_call_id=context.call_id,
                    root_call_id=context.root_call_id,
                    metadata=(context.metadata or EventMetadata(content_type="json"))
                    .with_content_type("json")
                    .with_terminal_outcome(outcome, execution_status=final_result["status"]),
                    seq=terminal_part_seq,
                )
            )

        async def _finalize_tool_result() -> None:
            nonlocal cached_summary, result_cache_duration_ms, tool_result_finalize_phase

            empty_output_marker = terminal_end_seen and final_result is None
            dispatch_outcome = _normalize_terminal_tool_dispatch_outcome(
                tool_name=tool_name,
                result=final_result,
                is_sub_agent=is_sub_agent,
                terminal_event_seen=terminal_event_seen,
                terminal_end_seen=terminal_end_seen,
                terminal_error_seen=terminal_error_seen,
                terminal_outcome=terminal_outcome,
                terminal_part_seq=terminal_part_seq,
            )
            # Mark an already-settled failure before any cache, setup, or
            # persistence await can be interrupted by cancellation.
            _mark_failed_tool_llmobs_span(tool_llmobs_handle, dispatch_outcome)

            finalize_error: BaseException | None = None
            try:
                _start_tool_result_finalize_phase()

                cached_summary = None
                if tool_call_id:
                    batch.tool_results[tool_call_id] = dispatch_outcome.to_batch_tool_result(
                        tool_name=tool_name,
                        retrieval_source=_response_part_type_for_dispatch(is_sub_agent),
                        cached_summary=None,
                    )
                cache_mode = getattr(tool_obj, "cache", "never") if tool_obj is not None else "never"
                if (
                    dispatch_outcome.kind == "completed"
                    and isinstance(dispatch_outcome.llm_result, dict)
                    and not empty_output_marker
                    and tool_name is not None
                    and tool_call_id is not None
                    and cache_mode != "never"
                    and saved_mock is None
                ):
                    cached_summary, result_cache_duration_ms = await _cache_tool_result(
                        dispatch_outcome.llm_result,
                        tool_name=tool_name,
                        tool_call_id=tool_call_id,
                        conversation_id=context.conversation_id,
                        mode=cache_mode,
                        context=context,
                        event_queue=batch.event_queue,
                        parent_call_id=tool_result_finalize_phase.call_id if tool_result_finalize_phase else None,
                    )
                    batch.tool_results[tool_call_id] = dispatch_outcome.to_batch_tool_result(
                        tool_name=tool_name,
                        retrieval_source=_response_part_type_for_dispatch(is_sub_agent),
                        cached_summary=cached_summary,
                    )

                # Synthetic progress is a live projection of the execution terminal,
                # not of the later durability attempt. Preserve the public SSE order:
                # a completed tool may subsequently emit ToolPersistenceError while
                # its LLM-visible result is replaced below.
                if emit_synthetic_terminal_progress and tool_call_id:
                    progress_phase, progress_status = dispatch_outcome.progress_projection
                    await batch.event_queue.put(
                        _synthetic_progress_event(
                            context=context,
                            tool_call_id=tool_call_id,
                            tool_name=tool_name or "<unknown>",
                            phase=progress_phase,
                            status=progress_status,
                            display_metadata=display_metadata,
                        )
                    )

                await _await_sub_agent_setup()
                await _await_tool_start()

                if context.conversation_id and tool_call_id and execution_part_started:
                    try:
                        if not dispatch_outcome.is_background_pending:
                            if dispatch_outcome.terminal_part_seq is None:
                                dispatch_outcome = dispatch_outcome.with_terminal_part_seq(context.next_seq())
                            if tool_call_id in batch.tool_request_part_seqs:
                                batch.tool_response_part_seqs[tool_call_id] = cast(
                                    int, dispatch_outcome.terminal_part_seq
                                )
                            tool_timing_ms: dict[str, int | bool] = {
                                "before_result_cache": int(
                                    ((tool_result_ready_time or time.perf_counter()) - tool_start_time) * 1000
                                ),
                                "total_before_persistence": int((time.perf_counter() - tool_start_time) * 1000),
                            }
                            if result_cache_duration_ms is not None:
                                tool_timing_ms["result_cache"] = result_cache_duration_ms
                                tool_timing_ms["result_cache_written"] = cached_summary is not None
                            # The same instant ``total_before_persistence`` measures
                            # to, in wall clock. Sent so the row's ``completed_at``
                            # is when the tool finished rather than when the outbox
                            # worker got round to applying the write.
                            tool_completed_at = utc_now_aware()
                            cached_meta: dict[str, Any] = {
                                "tool_timing_ms": tool_timing_ms,
                                "terminal_event_seq": dispatch_outcome.terminal_part_seq,
                                **stored_tool_results.tool_result_storage_metadata(dispatch_outcome.llm_result),
                            }
                            if dispatch_outcome.artifact_private_result:
                                cached_meta[ARTIFACT_PRIVATE_RESULT_METADATA_KEY] = True
                            if dispatch_outcome.terminal_outcome is not None:
                                cached_meta["terminal_outcome"] = dispatch_outcome.terminal_outcome
                            if runner_consumption_result is not None and runner_consumption_result.models_used:
                                cached_meta["models_used"] = runner_consumption_result.models_used
                                if runner_consumption_result.reasoning_effort is not None:
                                    cached_meta["primary_reasoning_effort"] = runner_consumption_result.reasoning_effort
                            if cached_summary is not None:
                                cached_meta[CACHED_TOOL_RESULT_KEY] = cached_summary
                            # Outbox the write so it survives a process kill between
                            # tool completion and DB commit. Keep the live seq only
                            # as replay metadata. ``complete_execution_part_atomic``
                            # allocates the response row's storage seq at apply time,
                            # avoiding collisions with intervening durable writes.
                            completion_payload: dict[str, Any] = {
                                "part_id": build_execution_part_id(context.conversation_id, tool_call_id),
                                "output_data": (
                                    # A cached declared dataset's tool_response part is the durable
                                    # source ref views bind to, so it keeps every row instead of the
                                    # client-bounded preview; history replays the cached profile.
                                    _tool_persistence_output_data(
                                        get_full_tool_result(dispatch_outcome.llm_result),
                                        is_sub_agent=is_sub_agent,
                                    )
                                    if cached_summary is not None
                                    and "cache_id" in cached_summary
                                    and tool_name is not None
                                    and dataset_declaration(tool_name) is not None
                                    else dispatch_outcome.persistence_output_data
                                ),
                                "error_info": dispatch_outcome.persistence_error_info,
                                "status": dispatch_outcome.persistence_status,
                                "extra_metadata": cached_meta,
                                "completed_at": tool_completed_at.isoformat(),
                            }
                            if is_sub_agent and dispatch_outcome.persistence_status in {"failed", "cancelled"}:
                                # The stopped sub-agent's background descendants stop with it.
                                completion_payload["descendant_cancellation"] = {
                                    "conversation_id": context.conversation_id,
                                    "parent_call_id": tool_call_id,
                                    "user_id": get_user_id(),
                                }
                            outbox_started_at = time.perf_counter()
                            try:
                                if foreground_join_is_eligible(context, batch.request_context):
                                    await enqueue_outbox_and_apply(HANDLER_COMPLETE_EXECUTION_PART, completion_payload)
                                else:
                                    await enqueue_outbox(HANDLER_COMPLETE_EXECUTION_PART, completion_payload)
                            finally:
                                record_outbox_enqueue_duration_metric(
                                    context,
                                    handler_name=HANDLER_COMPLETE_EXECUTION_PART,
                                    started_at=outbox_started_at,
                                )
                    except Exception as e:  # noqa: BLE001 — must not stall the event-queue drain
                        # enqueue_outbox does a synchronous INSERT; letting a
                        # SQLAlchemy/asyncpg error escape would skip tool-task
                        # completion and wedge execute() until its outer timeout.
                        # Settle this task, then the batch raises the failure once
                        # every sibling has settled.
                        logger.warning(
                            "Completing the execution part failed", event="tool.complete_part_failed", exc_info=True
                        )
                        finalize_error = e
                        _record_context_error(context, "ExecutionService.complete_execution_part", e)
                        _record_batch_persistence_error("ExecutionService.complete_execution_part", e)
                        if tool_call_id:
                            persistence_error = {
                                "error_message": (
                                    "Tool result persistence failed; the tool output was not made available "
                                    "to the agent because it could not be durably recorded."
                                ),
                                "error_type": "ToolPersistenceError",
                                "persistence_op": "ExecutionService.complete_execution_part",
                                "original_error_type": redact_text(type(e).__name__, max_chars=256),
                                "original_error_message": redact_text(str(e)),
                            }
                            dispatch_outcome = dispatch_outcome.replaced_by_persistence_failure(persistence_error)
                            _mark_failed_tool_llmobs_span(tool_llmobs_handle, dispatch_outcome)
                            cached_summary = None
                            batch.tool_results[tool_call_id] = dispatch_outcome.to_batch_tool_result(
                                tool_name=tool_name,
                                retrieval_source=_response_part_type_for_dispatch(is_sub_agent),
                                cached_summary=None,
                            )
                            await _emit_terminal_error_once(
                                Event.error(
                                    call_id=tool_call_id,
                                    error_message=persistence_error["error_message"],
                                    error_type=persistence_error["error_type"],
                                    parent_call_id=context.call_id,
                                    root_call_id=context.root_call_id,
                                    metadata=context.metadata,
                                    seq=context.next_seq(),
                                )
                            )

                final_tool_result_data: dict[str, Any] = {}
                if tool_call_id:
                    final_tool_result_data = dispatch_outcome.to_batch_tool_result(
                        tool_name=tool_name,
                        retrieval_source=_response_part_type_for_dispatch(is_sub_agent),
                        cached_summary=cached_summary,
                    )
                    batch.tool_results[tool_call_id] = final_tool_result_data

                if tool_llmobs_handle is not None:
                    try:
                        annotate_llmobs_span(
                            span=tool_llmobs_handle.span,
                            output_data={
                                "status": dispatch_outcome.kind,
                                "result": dispatch_outcome.persistence_output_data,
                                "error": dispatch_outcome.persistence_error_info,
                                "tool_call_id": tool_call_id,
                                "tool_name": tool_name,
                            },
                            metrics={"duration_ms": (time.perf_counter() - tool_start_time) * 1000},
                            tags={**tool_llmobs_tags, "status": dispatch_outcome.kind},
                        )
                    except Exception as _llmobs_err:  # noqa: BLE001 — observability must never crash the tool path
                        runtime_events.log_tool_llm_observation_output_failed(
                            logger, tool_name, type(_llmobs_err).__name__, exc_info=True
                        )
                    try:
                        tool_llmobs_handle.close()
                    except Exception as _llmobs_err:  # noqa: BLE001 — observability must never wedge tool completion
                        logger.warning(
                            f"LLMObs span close failed ({tool_name}): {type(_llmobs_err).__name__}",
                            event="tool.llm_observation.close_failed",
                            data={"tool_name": tool_name, "error_type": type(_llmobs_err).__name__},
                            exc_info=True,
                        )
            except BaseException as exc:
                finalize_error = exc
                if not isinstance(exc, (OperationCancelled, asyncio.CancelledError, GeneratorExit)):
                    mark_llmobs_span_error(
                        span=tool_llmobs_handle.span if tool_llmobs_handle is not None else None,
                        error_type=str(getattr(exc, "error_type", None) or type(exc).__name__),
                        error_message=str(getattr(exc, "error_message", None) or str(exc)),
                    )
                if tool_llmobs_handle is not None:
                    with contextlib.suppress(Exception):
                        tool_llmobs_handle.close()
                raise
            finally:
                if tool_result_finalize_phase is not None:
                    finalize_end = tool_result_finalize_phase.end_event(
                        context,
                        result={"status": dispatch_outcome.kind},
                        success=finalize_error is None,
                        error_type=type(finalize_error).__name__ if finalize_error else None,
                        error_message=str(finalize_error) if finalize_error else None,
                    )
                    _emit_trace_phase(finalize_end)
                    tool_result_finalize_phase = None

        try:
            prepared = self._prepare_tool_call(tool_call)
            tool_name = prepared.tool_name
            if tool_name == "wait_for_event" and batch.expected_tools != 1:
                raise ValueError("wait_for_event must be the only tool call in its turn")
            tool_call_id = prepared.tool_call_id
            raw_args = prepared.raw_args
            # Validate reserved citation references before start rows, approval,
            # queued payloads or effects. The model's raw call/history stays owned.
            tool_args = expand_citation_arguments(prepared.tool_args, batch.citation_invocation)
            if tool_args != prepared.tool_args:
                raw_args = serialize_tool_call_arguments(tool_args)
            tool_obj = prepared.tool_obj
            locked_arguments = prepared.locked_arguments
            filled_arguments = await self._filled_arguments(prepared, tool_args)
            is_sub_agent = prepared.is_sub_agent
            sub_agent_control_field_names = prepared.sub_agent_control_field_names
            tool_blocking = prepared.tool_blocking
            display_metadata = prepared.display_metadata
            effective_approval = prepared.effective_approval

            _llmobs_span_kind = "agent" if is_sub_agent else "tool"
            _llmobs_exec_role = "sub_agent" if is_sub_agent else "tool"
            tool_llmobs_tags = build_llmobs_context_tags(
                context,
                executable_name=tool_name,
                executable_role=_llmobs_exec_role,
                request_context=batch.request_context,
            )
            tool_llmobs_handle = start_llmobs_span(
                _llmobs_span_kind,
                name=tool_name,
                ml_app=resolve_ml_app(self.agent_name),
                session_id=context.conversation_id or context.root_call_id or context.call_id,
                tags=tool_llmobs_tags,
            )

            try:
                annotate_llmobs_span(
                    span=tool_llmobs_handle.span,
                    input_data={
                        "tool_call_id": tool_call_id,
                        "tool_name": tool_name,
                        "blocking": tool_blocking,
                        "arguments": tool_args,
                        "raw_arguments": {"length": len(raw_args), "present": bool(raw_args)},
                        "conversation_id": context.conversation_id,
                        "message_id": context.message_id,
                        "tenant_id": context.tenant_id,
                        "user_id": context.user_id,
                    },
                    tags={**tool_llmobs_tags, "tool.blocking": str(tool_blocking).lower()},
                )
            except Exception as _llmobs_err:  # noqa: BLE001 — observability must never crash the tool path
                runtime_events.log_tool_llm_observation_input_failed(
                    logger, tool_name, type(_llmobs_err).__name__, exc_info=True
                )

            # Resolve sub-agent-vs-tool dispatch constants once. The non-blocking
            # start event surfaces ``require_approval`` for approval-gated
            # executables; tools and sub-agents gate execution in the worker.

            saved_mock = (
                find_tool_mock(
                    batch.request_context.eval_tool_mocks if batch.request_context is not None else [], tool_obj
                )
                if tool_obj is not None and not is_sub_agent
                else None
            )
            dispatch_extra_additional_data: dict[str, Any] | None = {"mocked": True} if saved_mock is not None else None
            if (
                not tool_blocking
                and tool_obj is not None
                and effective_approval
                and effective_approval.enabled
                and saved_mock is None
            ):
                dispatch_extra_additional_data = {"require_approval": True}
            dispatch = _DispatchDescriptor(
                role="sub_agent" if is_sub_agent else "tool",
                job_id_prefix=job_identity.SUB_AGENT_ASYNC_JOB_ID_PREFIX
                if is_sub_agent
                else job_identity.TOOL_ASYNC_JOB_ID_PREFIX,
                operation="sub_agent_async" if is_sub_agent else "tool_async",
                extra_additional_data=dispatch_extra_additional_data,
            )

            # Resume a non-blocking job already on the job store before writing
            # any execution rows, so a replayed turn does not duplicate the
            # request row or the delegated-query row.
            if not tool_blocking and tool_obj is not None:
                existing_result = await self._resume_existing_non_blocking(
                    batch,
                    role=dispatch.role,
                    job_id_prefix=dispatch.job_id_prefix,
                    tool_call_id=tool_call_id,
                    tool_name=tool_name,
                    tool_args=tool_args,
                    filled_arguments=filled_arguments,
                    display_metadata=display_metadata,
                    extra_additional_data=dispatch.extra_additional_data,
                )
                if existing_result is not None:
                    final_result = existing_result
                    return

            # Record execution start in database
            if context.conversation_id:
                try:
                    tool_request_seq = context.next_seq()
                    batch.tool_request_part_seqs[tool_call_id] = tool_request_seq
                    part_type = _request_part_type_for_dispatch(is_sub_agent)
                    request_extra_metadata = _tool_request_extra_metadata(
                        batch, tool_call_id, saved_mock, filled_arguments
                    )
                    if not is_sub_agent:
                        request_extra_metadata = {
                            **(request_extra_metadata or {}),
                            "tool_replay_policy": tool_obj.side_effects,
                        }
                    execution_started_at = utc_now_aware()
                    _start_part_coro = asyncio.create_task(
                        ExecutionService.start_execution_part(
                            call_id=tool_call_id,
                            conversation_id=context.conversation_id,
                            tool_name=tool_name,
                            part_type=part_type,
                            input_data=tool_args,
                            parent_call_id=context.call_id,
                            root_call_id=context.root_call_id,
                            display_metadata=display_metadata,
                            seq=tool_request_seq,
                            status="queued" if not tool_blocking else "running",
                            extra_metadata=request_extra_metadata,
                        ),
                        name=f"start_execution_part_{tool_call_id}",
                    )
                except Exception as e:  # noqa: BLE001 — recorded, then dispatch fails closed
                    _record_context_error(context, "ExecutionService.start_execution_part", e)
                    raise

            eval_environment = batch.request_context.eval_environment if batch.request_context is not None else None
            if eval_environment is not None:
                require_eval_environment_tool_available(
                    eval_environment=eval_environment,
                    tool_name=tool_name,
                    arguments=tool_args,
                )

            if is_sub_agent and self._require_sub_agent_id(tool_obj, tool_name) in batch.unavailable_sub_agent_ids:
                raise self._unavailable_sub_agent_error(tool_name, batch.unavailable_sub_agent_ids)

            # Check for cancellation before executing the tool
            if context.cancellation_token and context.cancellation_token.is_set():
                raise OperationCancelled(tool_call_id, cancellation_token=context.cancellation_token)

            # The durable request row is the dispatch boundary (a failed-turn
            # retry reads it to know an action may have run), so no tool or
            # sub-agent, blocking or background, starts until it is written.
            if context.conversation_id:
                if _start_part_coro is not None and batch.trace_parent_call_id is not None:
                    async with _dispatch_child_phase(
                        context=context,
                        parent_call_id=batch.trace_parent_call_id,
                        emit=_emit_trace_phase,
                        name="start_execution_part",
                        label="Start execution part",
                        input_data={"tool_name": tool_name, "tool_call_id": tool_call_id},
                    ):
                        await _await_tool_start(raise_on_error=True)
                else:
                    await _await_tool_start(raise_on_error=True)

            sub_agent_approval_terminal_event = None
            if tool_blocking and is_sub_agent:
                sub_agent_approval_terminal_event = await _handle_sub_agent_approval_if_needed(tool_name, tool_call_id)
                if "blocking" in sub_agent_control_field_names:
                    tool_args["blocking"] = tool_blocking
                raw_args = json.dumps(tool_args, ensure_ascii=False)
                if sub_agent_approval_terminal_event is not None:
                    final_result = sub_agent_approval_terminal_event.content.get("result")
                    terminal_event_seen = True
                    terminal_end_seen = True
                    terminal_part_seq = sub_agent_approval_terminal_event.seq
                    terminal_outcome = (
                        (sub_agent_approval_terminal_event.metadata.additional_data or {}).get("terminal_outcome")
                        if sub_agent_approval_terminal_event.metadata is not None
                        else None
                    )
                    await batch.event_queue.put(sub_agent_approval_terminal_event)

            # Sub-agents share the tool_manager registry; dispatch through their
            # own runner so lifecycle emission is single-sourced. Each branch
            # yields one ``make_runner`` factory and one background-job
            # ``extra_config`` payload, then a single non-blocking dispatch path
            # and a single in-process runner path consume them below.
            if is_sub_agent and sub_agent_approval_terminal_event is None:
                setup_phase_events: list[Event] = []
                try:
                    async with _dispatch_child_phase(
                        context=context,
                        parent_call_id=batch.trace_parent_call_id,
                        emit=setup_phase_events.append,
                        name="prepare_sub_agent",
                        label="Prepare sub-agent",
                        input_data={"tool_name": tool_name, "tool_call_id": tool_call_id},
                    ) as setup_span:
                        (
                            make_runner,
                            dispatch_extra_config,
                            sub_agent_setup_task,
                        ) = await self._build_sub_agent_runner(
                            batch,
                            sub_agent=tool_obj,
                            tool_name=tool_name,
                            tool_call_id=tool_call_id,
                            raw_args=raw_args,
                            tool_args=tool_args,
                            sub_agent_control_field_names=sub_agent_control_field_names,
                            start_part_coro=_start_part_coro,
                            execution_part_started=execution_part_started,
                            execution_started_at=execution_started_at,
                        )
                        setup_span.result["history_message_count"] = len(
                            dispatch_extra_config.get("scoped_history", [])
                        )
                        await _await_sub_agent_setup(raise_on_error=True)
                finally:
                    for setup_phase_event in setup_phase_events:
                        with contextlib.suppress(asyncio.QueueFull):
                            batch.event_queue.put_nowait(setup_phase_event)
                if effective_approval and effective_approval.enabled:
                    dispatch_extra_config["approval_config"] = effective_approval.model_dump(mode="json")
            elif not is_sub_agent and tool_obj is not None:
                make_runner, dispatch_extra_config = await self._build_tool_runner(
                    batch,
                    tool_obj=tool_obj,
                    tool_name=tool_name,
                    tool_call_id=tool_call_id,
                    raw_args=raw_args,
                    locked_arguments=locked_arguments,
                    filled_arguments=filled_arguments,
                    execution_started_at=execution_started_at,
                )
            elif sub_agent_approval_terminal_event is None:
                raise ValueError(f"Unknown tool or sub-agent: {tool_name}")

            if sub_agent_approval_terminal_event is None and not tool_blocking:
                if is_sub_agent:
                    logger.info(
                        f"Dispatching non-blocking sub-agent '{tool_name}' "
                        f"(call_id={tool_call_id}, depth={context.depth})",
                        data={
                            "tool_name": tool_name,
                            "call_id": tool_call_id,
                            "depth": context.depth,
                        },
                    )
                final_result = await self._dispatch_non_blocking(
                    batch,
                    role=dispatch.role,
                    job_id_prefix=dispatch.job_id_prefix,
                    operation=dispatch.operation,
                    tool_call_id=tool_call_id,
                    tool_name=tool_name,
                    tool_args=tool_args,
                    filled_arguments=filled_arguments,
                    raw_args=raw_args,
                    display_metadata=display_metadata,
                    extra_config=dispatch_extra_config,
                    extra_additional_data=dispatch.extra_additional_data,
                )
                return

            # Blocking: build the in-process runner. Sub-agent setup writes were
            # awaited while preparing the runner, before it can stream.
            runner = None if sub_agent_approval_terminal_event is not None else make_runner()
            if runner is not None:
                _event_timeout = (
                    _execution_timeout_seconds(self.tool_manager, tool_name, tool_obj, float(DEFAULT_TOOL_TIMEOUT))
                    + settings.TOOL_CONCURRENCY_WAIT_SECONDS
                    + 30
                )
                # An agent can be silent while its descendant waits for tool
                # capacity. Both agent and tool watchdogs allow that wait.
                emit_synthetic_progress = not context.verbose and not _has_declared_progress(
                    tool_obj,
                    is_sub_agent=is_sub_agent,
                )
                consume_kwargs = {
                    "runner": runner,
                    "context": context,
                    "event_queue": batch.event_queue,
                    "tool_obj": tool_obj,
                    "tool_name": tool_name,
                    "tool_call_id": tool_call_id,
                    "is_sub_agent": is_sub_agent,
                    "display_metadata": display_metadata,
                    "emit_synthetic_progress": emit_synthetic_progress,
                    "event_timeout": _event_timeout,
                    "persist_foreground_interaction": self._persist_foreground_interaction,
                    "tool_request_seq": tool_request_seq,
                }
                if is_sub_agent and batch.trace_parent_call_id is not None:
                    runner_start_phase = TracePhase.start(
                        context,
                        "start_sub_agent_execution",
                        "Start sub-agent execution",
                        input_data={"tool_name": tool_name, "tool_call_id": tool_call_id},
                        parent_call_id=batch.trace_parent_call_id,
                    )
                    _emit_trace_phase(runner_start_phase.start_event())
                    consume_kwargs["runner_start_phase"] = runner_start_phase
                if is_sub_agent:
                    child_id = self._require_sub_agent_id(tool_obj, tool_name)
                    execution_guard_context = self._build_sub_agent_execution_guard(child_id)
                    if execution_guard_context is None:
                        runner_consumption_result = await _consume_runner_events(**consume_kwargs)
                    else:
                        async with execution_guard_context:
                            runner_consumption_result = await _consume_runner_events(**consume_kwargs)
                else:
                    runner_consumption_result = await _consume_runner_events(**consume_kwargs)
                final_result = runner_consumption_result.final_result
                terminal_part_seq = runner_consumption_result.terminal_part_seq
                terminal_event_seen = runner_consumption_result.terminal_event_seen
                terminal_end_seen = runner_consumption_result.terminal_end_seen
                terminal_error_seen = runner_consumption_result.terminal_error_seen
                terminal_outcome = runner_consumption_result.terminal_outcome
                if runner_consumption_result.terminal_error_forwarded:
                    terminal_error_emitted = True
                emit_synthetic_terminal_progress = emit_synthetic_progress

            tool_result_ready_time = time.perf_counter()

        except (DelegationParked, ApprovalDispatchParked) as exc:
            _validate_parked_tool_batch(exc, batch, tool_name)
            batch.parked = exc

        except OperationCancelled as exc:
            await _record_interrupted_tool_result(exc.terminal_outcome)
            return

        except Exception as e:  # noqa: BLE001 — top-level task handler, must record all errors
            logger.warning("Tool task failed", event="tool.task_failed", exc_info=True)
            tool_result_ready_time = time.perf_counter()
            safe_call_id = tool_call_id or context.call_id
            error_terminal_outcome = (
                TERMINAL_OUTCOME_EXECUTION_TIMEOUT
                if isinstance(e, (asyncio.TimeoutError, TimeoutError)) or getattr(e, "error_type", None) == "TIMEOUT"
                else None
            )

            error_result: dict[str, Any] = {
                "error_message": redact_text(_exception_message(e)),
                "error_type": redact_text(getattr(e, "error_type", type(e).__name__), max_chars=256),
            }
            safe_mcp_details: dict[str, Any] | None = None
            if error_result["error_type"] in {
                "MCP_AUTH_REQUIRED",
                "MCP_REAUTH_REQUIRED",
                "MCP_INTERACTIVE_AUTH_REQUIRED",
            }:
                raw_details = getattr(e, "details", None)
                if isinstance(raw_details, dict):
                    allowed_keys = {
                        "auth_type",
                        "credential_scope",
                        "reason",
                        "resume_safe",
                        "server_id",
                        "server_name",
                        "server_display_name",
                    }
                    safe_mcp_details = {
                        key: value
                        for key, value in raw_details.items()
                        if key in allowed_keys and isinstance(value, (str, bool))
                    }
                    if safe_mcp_details:
                        error_result["details"] = safe_mcp_details
            if error_terminal_outcome is not None:
                error_result["terminal_outcome"] = error_terminal_outcome

            if (retryable := getattr(e, "is_retryable", None)) is not None:
                error_result["retryable"] = retryable
            final_result = error_result
            terminal_outcome = error_terminal_outcome
            terminal_error_seen = True
            terminal_event_seen = True

            if tool_call_id and not context.verbose and not _has_declared_progress(tool_obj, is_sub_agent=is_sub_agent):
                emit_synthetic_terminal_progress = True

            terminal_part_seq = context.next_seq()
            error_event = Event.error(
                call_id=safe_call_id,
                error_message=error_result["error_message"],
                error_type=error_result["error_type"],
                parent_call_id=context.call_id,
                root_call_id=context.root_call_id,
                metadata=(
                    (context.metadata or EventMetadata(content_type="json")).with_terminal_outcome(
                        error_terminal_outcome,
                        execution_status="failed",
                    )
                    if error_terminal_outcome is not None
                    else context.metadata
                ),
                seq=terminal_part_seq,
                details=safe_mcp_details,
            )
            await _emit_terminal_error_once(error_event)

        except asyncio.CancelledError:
            if context.cancellation_token and context.cancellation_token.is_set():
                await _record_interrupted_tool_result(cancelled_outcome(context.cancellation_token))
                return
            raise

        finally:
            if batch.parked is not None:
                # Its request remains open until the same job resumes from the
                # persisted wait result. No synthetic failure/result is input.
                if tool_llmobs_handle is not None:
                    with contextlib.suppress(Exception):
                        annotate_llmobs_span(
                            span=tool_llmobs_handle.span,
                            tags={**tool_llmobs_tags, "status": "waiting"},
                        )
                        tool_llmobs_handle.close()
            else:
                await _finalize_tool_result()
