# pyright: reportOptionalMemberAccess=false, reportAttributeAccessIssue=false
"""ToolExecutor — concurrent tool execution + event streaming for Agent."""

import asyncio
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable
import contextlib
import dataclasses
from dataclasses import dataclass
from datetime import datetime
import json
import time
from typing import TYPE_CHECKING, Any, cast

from agentflow_core import stored_tool_results
from agentflow_core.agents.foreground_continuations import foreground_join_is_eligible
from agentflow_core.agents.hydration_retention import evict_tool_results_for_compaction
from agentflow_core.agents.tool_dispatch import (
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
    _ToolCallBatch,
    _validate_parked_tool_batch,
    _validate_sub_agent_modified_arguments,
    _with_replay_stable_arguments,
    rebuild_tool_history,
)
from agentflow_core.agents.tool_progress_events import _has_declared_progress, _synthetic_progress_event
from agentflow_core.agents.tool_runners import ToolRunnersMixin
from agentflow_core.artifacts.child_drafts import ARTIFACT_PRIVATE_RESULT_METADATA_KEY
from agentflow_core.artifacts.result_preview import get_full_tool_result
from agentflow_core.cancellation import OperationCancelled, cancelled_outcome
from agentflow_core.catalog.agent_relationship_authority_service import (
    InactiveSubAgentRelationshipError,
    require_active_sub_agent_relationships,
)
from agentflow_core.catalog.agent_tool_assignment_service import require_active_agent_tools
from agentflow_core.catalog.execution_guard import execution_guard, execution_start_guard
from agentflow_core.citations.authority import response_source_hint
from agentflow_core.citations.egress import expand_citation_arguments
from agentflow_core.citations.keys import CITATION_SOURCE_HINT_KEY
from agentflow_core.config.settings import DEFAULT_TOOL_TIMEOUT, settings
from agentflow_core.context.message_roles import MessageRole
from agentflow_core.context.system_context import wrap_system_reminders
from agentflow_core.context.tool_context import (
    bind_client_capabilities_from_request_context,
    bind_resource_scopes_from_request_context,
    bind_tool_approval_policies_from_request_context,
    ensure_request_cache,
    get_auth_principal,
    get_user_id,
)
from agentflow_core.context.trace_tags import build_llmobs_context_tags
from agentflow_core.conversations.history_rebuilder import (
    REASONING_PROVENANCE_KEY,
    reasoning_artifact_for_message,
    serialize_tool_call_arguments,
)
from agentflow_core.database.connection import get_database
from agentflow_core.database.job_control import job_identity
from agentflow_core.database.job_control.root_turn_authority import check_current_root_turn
from agentflow_core.evals.dispatcher import require_eval_environment_tool_available
from agentflow_core.evals.tool_behavior import find_tool_mock
from agentflow_core.exceptions import ToolNotFoundError
from agentflow_core.execution.approval_dispatch import ApprovalDispatchParked
from agentflow_core.execution.delegation_events import DelegationParked
from agentflow_core.execution.recording import ExecutionService
from agentflow_core.execution.runtime_context import RuntimeContext
from agentflow_core.execution.scoped_runtime import (
    executable_is_enabled_by_runtime_decisions,
    runtime_resource_decisions,
)
from agentflow_core.execution.trace_phases import TracePhase, TracePhaseRecorder, queue_trace_phase_persistence
from agentflow_core.execution_contract import (
    CACHED_TOOL_RESULT_KEY,
    HANDLER_COMPLETE_EXECUTION_PART,
    TERMINAL_OUTCOME_EXECUTION_TIMEOUT,
    ExecutionType,
    build_execution_part_id,
)
from agentflow_core.installation.tool_runtime_policy import require_tool_runtime_enabled
from agentflow_core.llm.model_registry import normalize_supported_model_id
from agentflow_core.model_requests.message_seq import SEQ_KEY
from agentflow_core.models.call_overrides import LLMCallOverrides
from agentflow_core.models.events import USER_INTERACTION_WAIT_TERMINAL_EVENTS
from agentflow_core.models.executable import (
    Event,
    EventMetadata,
    EventType,
    ExecutionContext,
    adopt_owned_seq_block,
    ensure_owned_seq_capacity,
)
from agentflow_core.observability import runtime_events
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.observability.llmobs import (
    annotate_llmobs_span,
    mark_llmobs_span_error,
    resolve_ml_app,
    start_llmobs_span,
)
from agentflow_core.observability.tracing import start_span as _te_start_span
from agentflow_core.outbox.outbox_latency import record_outbox_enqueue_duration_metric
from agentflow_core.outbox_service import enqueue_outbox, enqueue_outbox_and_apply
from agentflow_core.security.redaction import redact_text
from agentflow_core.tools.executable_approval import (
    approval_terminal_event_from_event,
    handle_executable_approval_workflow,
)
from agentflow_core.tools.result_summarizers import dataset_declaration
from agentflow_core.tools.retired import retired_tool_error
from agentflow_core.tools.runtime_context import ToolRuntimeSnapshot
from agentflow_core.tools.tool import TOOL_RUNTIME_VISIBILITY_DIRECT_ONLY
from agentflow_core.utils.datetime_utils import utc_now_aware
from agentflow_core.utils.db_session import session_scope

if TYPE_CHECKING:
    from agentflow_core.agents.conversation_memory import ConversationMemoryManager
    from agentflow_core.tools.runtime_context import ToolRuntimeContext
    from agentflow_core.tools.tool_manager import ToolManager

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
        dispatch = _ToolDispatch(
            executor=self,
            tool_calls=tool_calls,
            context=context,
            content=content,
            reasoning_content=reasoning_content,
            thinking_blocks=thinking_blocks,
            reasoning_provenance=reasoning_provenance,
            reasoning_items=reasoning_items,
            params=params,
            request_context=request_context,
            system_messages=system_messages,
            runtime_context_messages=runtime_context_messages,
            tools=tools,
            response_reserve_tokens=response_reserve_tokens,
            trace_parent_call_id=trace_parent_call_id,
            turn_budget_checkpoint=turn_budget_checkpoint,
        )
        if not dispatch.tool_calls:
            return

        dispatch.filter_calls()
        if not dispatch.tool_calls:
            return

        for authorization_event in await dispatch.authorize():
            yield authorization_event

        dispatch.prepare_batch()

        dispatch.start_dispatch()
        try:
            # Shared root/tenant admission owns actual operations. Coordination
            # waits must not hold an outer batch permit needed by their children.

            dispatch.start_tasks()
            abort = False
            pending_user_interactions: set[str] = set()
            # A full queue can drop the best-effort completion sentinel. Once
            # every task has finalized, drain the queued events and finish
            # without waiting for a sentinel that can no longer arrive.
            while (
                dispatch.batch.completed_count < dispatch.batch.expected_tools or not dispatch.batch.event_queue.empty()
            ):
                try:
                    drain_timeout = None if pending_user_interactions else dispatch.queue_drain_timeout
                    event = await asyncio.wait_for(dispatch.batch.event_queue.get(), timeout=drain_timeout)
                except asyncio.TimeoutError:
                    runtime_events.log_tool_event_queue_drain_timeout(
                        logger,
                        dispatch.queue_drain_timeout,
                        dispatch.batch.expected_tools,
                        dispatch.batch.completed_count,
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
                async for event in dispatch.drain_interrupted_tasks():
                    yield event
            for terminal in dispatch.deferred_terminals:
                yield terminal
        except BaseException as exc:
            dispatch.dispatch_finalize_error = exc
            raise
        finally:
            dispatch.finish_dispatch()

        # The queue sentinel means every tool task has finished. Teardown of the
        # queue and the dispatch span still runs before history reconstruction,
        # so keep that serial seam out of the untraced runtime bucket.
        if dispatch.dispatch_finalize_end is not None:
            yield dispatch.dispatch_finalize_end
        # A tool call whose rows were not recorded would vanish from the timeline, the trace, and every later
        # history rebuild while its result still reached the model, so the turn fails instead of answering.
        if dispatch.batch.persistence_error is not None:
            raise dispatch.batch.persistence_error
        if dispatch.batch.parked is not None:
            raise dispatch.batch.parked

        if (
            context.conversation_id
            and dispatch.batch.observed_seqs
            and max(dispatch.batch.observed_seqs) >= context.seq_counter
        ):
            await adopt_owned_seq_block(context)
        context.observed_part_seqs.update(dispatch.batch.observed_seqs)

        # Rebuild the tool-result history before the memory manager compacts it.
        # This is serial work after the concurrent tools complete, so it must not
        # be included in any tool's own duration.
        history_rebuild_phase_events: list[Event] = []
        try:
            await rebuild_tool_history(dispatch, history_rebuild_phase_events)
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
        await dispatch.evict_results()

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
        return await _ToolRun(executor=self, tool_call=tool_call, batch=batch).execute()


@dataclass(eq=False, repr=False)
class _ToolDispatch:
    """Manage the ordered tasks, results and history of a single tool batch."""

    executor: ToolExecutor
    tool_calls: list[dict[str, Any]]
    context: ExecutionContext
    content: str
    reasoning_content: str
    thinking_blocks: list[dict[str, Any]] | None
    reasoning_provenance: dict[str, Any] | None
    reasoning_items: dict[str, Any] | None
    params: LLMCallOverrides
    request_context: RuntimeContext | None
    system_messages: list[dict[str, Any]] | None
    runtime_context_messages: list[dict[str, Any]] | None
    tools: list[dict[str, Any]] | None
    response_reserve_tokens: int | None
    trace_parent_call_id: str | None
    turn_budget_checkpoint: dict[str, int | bool] | None

    def filter_calls(self) -> None:
        ensure_request_cache()

        # Provider history requires one result for each advertised tool call. Keep only executable
        # calls in that sequence, and report rejected calls separately to the next model turn.
        well_formed: list[dict[str, Any]] = []
        for tool_call in self.tool_calls:
            if _is_well_formed_tool_call(tool_call):
                well_formed.append(tool_call)
                continue
            name = _tool_call_function_name(tool_call)
            malformed = ValueError(f"Dropped malformed tool call (id={tool_call.get('id')!r}, name={name!r})")
            runtime_events.log_tool_arguments_malformed(
                logger, self.executor.agent_name, tool_call.get("id"), name, str(malformed)
            )
            _record_context_error(self.context, "ToolExecutor.malformed_tool_call", malformed)
        if rejected := len(self.tool_calls) - len(well_formed):
            self.context.conversation_history.append(
                {
                    "role": MessageRole.USER,
                    "content": wrap_system_reminders(
                        f"{rejected} tool call(s) were not executed because the call ID or function name was missing. "
                        "Use the tool results to identify completed calls. Retry only missing actions still needed."
                    ),
                }
            )
        self.tool_calls = well_formed

    async def authorize(self) -> list[Event]:
        # Cached Agent objects are construction accelerators, never execution
        # permission. Recheck the whole plain-tool batch against the active DB
        # assignment snapshot immediately before creating any runners. Plain
        # tools validate assignment/config identity; sub-agents validate the
        # active parent-child relationship.
        requested_tool_names: set[str] = set()
        requested_sub_agent_ids: set[str] = set()
        for tool_call in self.tool_calls:
            name = _tool_call_function_name(tool_call)
            if name is None:
                continue
            tool_obj = self.executor.tool_manager.get_tool(name)
            if tool_obj is None:
                # Unknown tool names are left for the dispatch loop, which fails
                # them with tool-not-found; there is no assignment to recheck.
                continue
            if tool_obj.role == ExecutionType.SUB_AGENT:
                requested_sub_agent_ids.add(self.executor._require_sub_agent_id(tool_obj, name))
            else:
                requested_tool_names.add(tool_obj.name)

        # At most two owners (the inherited scope and this worker's own
        # background-only assignments), checked in one session.
        tool_names_by_owner: dict[str, tuple[set[str], dict[str, str] | None]] = {}
        for requested_name in sorted(requested_tool_names):
            owner_id, owner_fingerprints = self.executor._tool_assignment_owner(requested_name)
            if owner_id is not None:
                tool_names_by_owner.setdefault(owner_id, (set(), owner_fingerprints))[0].add(requested_name)
        recheck_tools = bool(tool_names_by_owner)
        relationship_parent_id = self.executor.sub_agent_parent_id if requested_sub_agent_ids else None
        self.unavailable_sub_agent_ids: frozenset[str] = frozenset()
        if recheck_tools or relationship_parent_id is not None:
            # A DB round trip that every tool in the batch waits behind, on the
            # deliberately small per-tenant pool. It is the serial head of the
            # dispatch phase, so time spent here is not time spent in any tool.
            authorization_events: list[Event] = []
            async with _dispatch_child_phase(
                context=self.context,
                parent_call_id=self.trace_parent_call_id,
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
                            runtime_fingerprints=self.executor.runtime_tool_fingerprints,
                        )
                    if relationship_parent_id is not None:
                        try:
                            await require_active_sub_agent_relationships(
                                db,
                                relationship_parent_id,
                                requested_sub_agent_ids,
                                self.executor.expected_sub_agent_fingerprints,
                                session=recheck_session,
                            )
                        except InactiveSubAgentRelationshipError as exc:
                            # Calling a child this agent may no longer delegate to is a bad call, not a broken
                            # run: each such call fails as its own tool result and the rest of the batch runs.
                            self.unavailable_sub_agent_ids = frozenset(exc.child_ids)
            return authorization_events
        return []

    def prepare_batch(self) -> None:
        turn_params = dataclasses.replace(
            self.params,
            model=(
                normalize_supported_model_id(self.params.model, field_name="model override")
                if self.params.model is not None
                else None
            ),
        )
        bind_client_capabilities_from_request_context(self.request_context)
        bind_resource_scopes_from_request_context(self.request_context)
        bind_tool_approval_policies_from_request_context(self.request_context)

        self.tool_calls = [
            _with_replay_stable_arguments(
                tool_call,
                sub_agent_args_schema=self.executor._sub_agent_args_schema(tool_call["function"]["name"]),
            )
            for tool_call in self.tool_calls
        ]
        # The turn's reasoning artifact (signed ``thinking_blocks``, encrypted
        # ``reasoning_items`` or per-call Gemini thought signatures) replays
        # verbatim to the model and provider account named by its provenance.
        # ``reasoning_content`` is the readable text; only plaintext-reasoning
        # models receive it back.
        assistant_msg: dict[str, Any] = {
            "role": MessageRole.ASSISTANT,
            "tool_calls": self.tool_calls,
        }
        if self.content and self.content.strip():
            assistant_msg["content"] = self.content
        if self.reasoning_content:
            assistant_msg["reasoning_content"] = self.reasoning_content
        if self.thinking_blocks:
            assistant_msg["thinking_blocks"] = self.thinking_blocks
        if self.reasoning_items:
            assistant_msg["reasoning_items"] = self.reasoning_items
        if self.reasoning_provenance is not None:
            assistant_msg[REASONING_PROVENANCE_KEY] = self.reasoning_provenance
        turn_reasoning_artifact = reasoning_artifact_for_message(assistant_msg)
        turn_reasoning_anchor_call_id = self.tool_calls[0].get("id") if turn_reasoning_artifact is not None else None
        if self.context.citation_invocation is not None:
            assistant_msg[CITATION_SOURCE_HINT_KEY] = response_source_hint(self.context.citation_invocation.authority)
        self.assistant_tool_turn_index = len(self.context.conversation_history)
        self.executor._append_history_message(self.context, assistant_msg)

        # At most one missing-result terminal per admitted call. Keep these
        # outside the bounded progress queue so shielded teardown never blocks.
        self.deferred_terminals: list[Event] = []
        self.admitted_call_ids = {call["id"] for call in self.tool_calls}
        self.batch = _ToolCallBatch(
            context=self.context,
            event_queue=asyncio.Queue(maxsize=200),
            tool_results={},
            tool_request_part_seqs={},
            tool_response_part_seqs={},
            history_cutoff_seq=self.context.seq_counter,
            assistant_tool_turn_index=self.assistant_tool_turn_index,
            completed_count=0,
            expected_tools=len(self.tool_calls),
            params=turn_params,
            request_context=self.request_context,
            turn_reasoning_artifact=turn_reasoning_artifact,
            turn_reasoning_anchor_call_id=turn_reasoning_anchor_call_id,
            citation_invocation=self.context.citation_invocation,
            trace_parent_call_id=self.trace_parent_call_id,
            unavailable_sub_agent_ids=self.unavailable_sub_agent_ids,
            turn_budget_checkpoint=self.turn_budget_checkpoint,
        )

    def start_dispatch(self) -> None:
        self.spawned_tasks: list[asyncio.Task[Any]] = []
        self.dispatch_finalize_phase: TracePhase | None = None
        self.dispatch_finalize_end: Event | None = None
        self.dispatch_finalize_error: BaseException | None = None
        self._te_dispatch_cm = _te_start_span(
            "tool_executor.dispatch",
            resource=f"{len(self.tool_calls)}_tools",
            tags={"concurrent_calls": len(self.tool_calls), "agent.name": self.executor.agent_name},
        )
        self._te_dispatch_span = self._te_dispatch_cm.__enter__()

    def start_tasks(self) -> None:
        barrier: asyncio.Task[Any] | None = None
        parallel_group: list[asyncio.Task[Any]] = []
        for tool_call in self.tool_calls:
            mode = self.executor._tool_dispatch_order(tool_call)
            dependencies: tuple[asyncio.Task[Any], ...] = ()
            if mode == "serial" and parallel_group:
                dependencies = tuple(parallel_group)
            elif mode != "coordination" and barrier is not None:
                dependencies = (barrier,)
            task = asyncio.create_task(self._run_tool_task(tool_call, dependencies))
            self.spawned_tasks.append(task)
            if mode == "serial":
                barrier = task
                parallel_group = []
            elif mode == "parallel":
                parallel_group.append(task)

        max_tool_timeout = float(DEFAULT_TOOL_TIMEOUT)
        for tool_call in self.tool_calls:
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
                resolved_name = self.executor.tool_manager.resolve_tool_name(name)
                tool_obj = self.executor.tool_manager.get_tool(resolved_name)
            max_tool_timeout = max(
                max_tool_timeout,
                _execution_timeout_seconds(
                    self.executor.tool_manager, resolved_name, tool_obj, float(DEFAULT_TOOL_TIMEOUT)
                ),
            )
        self.queue_drain_timeout = max_tool_timeout + 60

    def record_interrupted_calls(self) -> None:
        token = self.context.cancellation_token
        request_cancelled = token is not None and token.is_set()
        for tool_call in self.tool_calls:
            # ``tool_calls`` is the filtered well-formed set, so every
            # ``id`` is a non-empty string.
            tool_call_id = tool_call["id"]
            if tool_call_id in self.batch.tool_results:
                continue
            tool_name = _tool_call_function_name(tool_call)
            result = (
                _interrupted_tool_result(cancelled_outcome(token))
                if token is not None and request_cancelled
                else _incomplete_tool_result(tool_name)
            )
            self.batch.tool_results[tool_call_id] = {
                "tool_name": tool_name,
                "result": result,
                "success": request_cancelled and result["status"] == "cancelled",
                "retrieval_source": _response_part_type_for_dispatch(False),
            }

    async def drain_interrupted_tasks(self) -> "AsyncIterator[Event]":
        for task in self.spawned_tasks:
            if not task.done():
                task.cancel()
        # Drain the queue *concurrently* with the cancellation gather. A
        # task blocked on a full ``maxsize=200`` queue ``put`` would lose
        # its terminal event if we cancelled-and-gathered without a
        # consumer: ``task.cancel()`` interrupts the pending put before the
        # event lands. Keep consuming so those puts complete (and forward
        # their events) while the tasks unwind, all under the bounded 5s
        # budget so a genuinely hung task can't wedge teardown.
        unwind = asyncio.ensure_future(asyncio.gather(*self.spawned_tasks, return_exceptions=True))
        unwind_deadline = asyncio.get_running_loop().time() + 5.0
        while True:
            remaining = unwind_deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                break
            try:
                drained = await asyncio.wait_for(self.batch.event_queue.get(), timeout=min(0.05, remaining))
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
        self.record_interrupted_calls()
        while not self.batch.event_queue.empty():
            trailing = self.batch.event_queue.get_nowait()
            if trailing is not None:
                yield trailing

    def finish_dispatch(self) -> None:
        for t in self.spawned_tasks:
            if not t.done():
                t.cancel()
        try:
            self._te_dispatch_span.set_tag("tools.completed", self.batch.completed_count)
            self._te_dispatch_cm.__exit__(None, None, None)
        except (ValueError, TypeError, RuntimeError):
            pass
        if self.dispatch_finalize_phase is not None:
            self.dispatch_finalize_end = self.dispatch_finalize_phase.end_event(
                self.context,
                result={"tool_call_count": self.batch.expected_tools},
                success=self.dispatch_finalize_error is None,
                error_type=type(self.dispatch_finalize_error).__name__ if self.dispatch_finalize_error else None,
                error_message=str(self.dispatch_finalize_error) if self.dispatch_finalize_error else None,
            )
            self.dispatch_finalize_phase = None
            queue_trace_phase_persistence(self.context, self.dispatch_finalize_end)

    async def evict_results(self) -> None:
        # happens only in the pre-request context check before the next model call.
        is_sub_agent = bool(self.context.parent_call_id)
        checkpoint_scope_key = self.executor.agent_state_scope_key if is_sub_agent else None
        history_model = self.batch.params.model or self.context.active_model
        if (
            history_model is not None
            and self.context.conversation_id is not None
            and (not is_sub_agent or checkpoint_scope_key is not None)
        ):
            eviction = await evict_tool_results_for_compaction(
                self.context.conversation_history or [],
                conversation_id=self.context.conversation_id,
                scope_key=checkpoint_scope_key,
                model=history_model,
                memory_manager=self.executor.memory_manager,
                compaction_forced=False,
            )
            if eviction is not None:
                self.context.note_history_rewrite("eviction", eviction.removed_tokens)

    async def _mark_tool_task_complete(self) -> bool:
        self.batch.completed_count += 1
        if self.batch.completed_count == self.batch.expected_tools and self.batch.trace_parent_call_id is not None:
            self.dispatch_finalize_phase = TracePhase.start(
                self.context,
                "finalize_tool_dispatch",
                "Finalize tool dispatch",
                parent_call_id=self.batch.trace_parent_call_id,
                input_data={"tool_call_count": self.batch.expected_tools},
            )
            self._enqueue_event_nowait(self.dispatch_finalize_phase.start_event())
        return self.batch.completed_count == self.batch.expected_tools

    async def _record_missing_tool_result(self, call: dict[str, Any]) -> None:
        tool_call_id = call.get("id")
        if not isinstance(tool_call_id, str) or not tool_call_id.strip():
            return
        if self.batch.parked is not None or tool_call_id in self.batch.tool_results:
            return

        token = self.context.cancellation_token
        request_cancelled = token is not None and token.is_set()
        tool_name = _tool_call_function_name(call)
        result = (
            _interrupted_tool_result(cancelled_outcome(token))
            if token is not None and request_cancelled
            else _incomplete_tool_result(tool_name)
        )
        self.batch.tool_results[tool_call_id] = {
            "tool_name": tool_name,
            "result": result,
            "success": request_cancelled and result["status"] == "cancelled",
            "retrieval_source": _response_part_type_for_dispatch(False),
        }
        if request_cancelled:
            self._enqueue_event_nowait(
                Event.end(
                    call_id=tool_call_id,
                    result=result,
                    parent_call_id=self.context.call_id,
                    root_call_id=self.context.root_call_id,
                    metadata=(self.context.metadata or EventMetadata(content_type="json"))
                    .with_content_type("json")
                    .with_terminal_outcome(result["terminal_outcome"], execution_status=result["status"]),
                    seq=self.context.next_seq(),
                )
            )
            return
        self._enqueue_event_nowait(
            Event.error(
                call_id=tool_call_id,
                error_message=result["error_message"],
                error_type=result["error_type"],
                parent_call_id=self.context.call_id,
                root_call_id=self.context.root_call_id,
                metadata=self.context.metadata,
                seq=self.context.next_seq(),
            )
        )

    def _enqueue_event_nowait(self, event: Event) -> None:
        try:
            self.batch.event_queue.put_nowait(event)
        except asyncio.QueueFull:
            if event.call_id in self.admitted_call_ids and event.type in (EventType.END, EventType.ERROR):
                self.deferred_terminals.append(event)
            # Trace phases are persisted separately and may lose live
            # visibility; a tool terminal must still reach its client.

    async def _run_tool_task(self, call: dict[str, Any], dependencies: tuple[asyncio.Task[Any], ...] = ()) -> None:
        tool_task_phase = None
        try:
            await ensure_owned_seq_capacity(self.context)
            if self.trace_parent_call_id is not None:
                tool_task_phase = TracePhase.start(
                    self.context,
                    "run_tool_task",
                    "Run tool task",
                    parent_call_id=self.trace_parent_call_id,
                    input_data={"tool_call_id": call.get("id")},
                )
                self._enqueue_event_nowait(tool_task_phase.start_event())
            if dependencies:
                # Cancelling a queued call must not cancel the operation
                # it depends on. Every admitted call still finalizes below.
                await asyncio.shield(asyncio.gather(*dependencies, return_exceptions=True))
            if self.batch.parked is not None:
                return
            await self.executor._run_single_tool(call, self.batch)
        except BaseException as exc:  # noqa: BLE001 — cancellation still finalizes each admitted call
            if isinstance(exc, (asyncio.CancelledError, GeneratorExit)):
                raise
            if isinstance(exc, Exception):
                _record_context_error(self.context, "ToolExecutor._run_tool_task", exc)
                return
            raise
        finally:
            # Shield so a force-cancel (timeout/cancel abort calls
            # ``task.cancel()``) cannot re-raise out of the first await and
            # skip the terminal-result + completion bookkeeping — that would
            # leave the assistant tool_calls message without a matching
            # tool-result and wedge the next LLM turn.
            try:
                await asyncio.shield(self._finalize_tool_task(call, tool_task_phase))
            except BaseException as exc:  # noqa: BLE001 — preserve control-exception propagation
                if isinstance(exc, (asyncio.CancelledError, GeneratorExit)):
                    raise
                _record_context_error(self.context, "ToolExecutor._finalize_tool_task", exc)

    async def _finalize_tool_task(self, call: dict[str, Any], tool_task_phase: TracePhase | None) -> None:
        all_tasks_complete = False
        task_error: BaseException | None = None
        try:
            await self._record_missing_tool_result(call)
            all_tasks_complete = await self._mark_tool_task_complete()
        except BaseException as exc:
            task_error = exc
            all_tasks_complete = self.batch.completed_count == self.batch.expected_tools
            raise
        finally:
            if tool_task_phase is not None:
                await ensure_owned_seq_capacity(self.context)
                tool_task_end = tool_task_phase.end_event(
                    self.context,
                    result={"tool_call_id": call.get("id")},
                    success=task_error is None,
                    error_type=type(task_error).__name__ if task_error else None,
                    error_message=str(task_error) if task_error else None,
                )
                self._enqueue_event_nowait(tool_task_end)
                queue_trace_phase_persistence(self.context, tool_task_end)
            if all_tasks_complete:
                # Best-effort, non-blocking: under the shielded finalize a
                # blocking put on a full queue would stall teardown. The drain
                # loop also observes completed_count after draining queued
                # events, so a dropped sentinel cannot wedge completion.
                with contextlib.suppress(asyncio.QueueFull):
                    self.batch.event_queue.put_nowait(None)


@dataclass(eq=False, repr=False)
class _ToolRun:
    """Run one tool call and settle its terminal result and durable execution part."""

    executor: ToolExecutor
    tool_call: dict[str, Any]
    batch: _ToolCallBatch

    async def execute(self) -> None:
        check_current_root_turn()
        self.context = self.batch.context
        raw_tool_name = (self.tool_call.get("function") or {}).get("name")
        raw_tool_call_id = self.tool_call.get("id")
        self.tool_name = raw_tool_name if isinstance(raw_tool_name, str) and raw_tool_name.strip() else None
        self.tool_call_id = raw_tool_call_id if isinstance(raw_tool_call_id, str) and raw_tool_call_id.strip() else None
        self.raw_args = (self.tool_call.get("function") or {}).get("arguments", "")
        self.tool_args: dict[str, Any] = {}
        self.final_result: Any = None
        self.runner = None
        self.runner_start_phase: TracePhase | None = None
        self.tool_result_finalize_phase: TracePhase | None = None
        self.tool_obj: Any = None
        self.is_sub_agent = False
        self.display_metadata: dict[str, Any] | None = None
        self.tool_request_seq: int | None = None
        self.terminal_part_seq: int | None = None
        self.cached_summary: dict | None = None
        self.tool_blocking: bool = True
        self.tool_start_time = time.perf_counter()
        self.tool_llmobs_handle = None
        self.tool_llmobs_tags: dict[str, str] = {}
        self.terminal_outcome: str | None = None
        self.execution_part_started = False
        self._start_part_coro = None
        self.sub_agent_setup_task: asyncio.Task[tuple[bool, list[tuple[str, BaseException]]]] | None = None
        self.terminal_error_emitted = False
        self.terminal_event_seen = False
        self.terminal_end_seen = False
        self.terminal_error_seen = False
        self.effective_approval = None
        self.runner_consumption_result: _RunnerConsumptionResult | None = None
        self.tool_result_ready_time: float | None = None
        self.result_cache_duration_ms: int | None = None
        self.execution_started_at: datetime | None = None
        self.emit_synthetic_terminal_progress = False

        try:
            await self._prepare_call()
            # request row or the delegated-query row.
            if not self.tool_blocking and self.tool_obj is not None:
                existing_result = await self.executor._resume_existing_non_blocking(
                    self.batch,
                    role=self.dispatch.role,
                    job_id_prefix=self.dispatch.job_id_prefix,
                    tool_call_id=self.prepared.tool_call_id,
                    tool_name=self.prepared.tool_name,
                    tool_args=self.tool_args,
                    filled_arguments=self.filled_arguments,
                    display_metadata=self.display_metadata,
                    extra_additional_data=self.dispatch.extra_additional_data,
                )
                if existing_result is not None:
                    self.final_result = existing_result
                    return

            await self._start_execution()

            await self._prepare_runner()

            if self.sub_agent_approval_terminal_event is None and not self.tool_blocking:
                if self.is_sub_agent:
                    logger.info(
                        f"Dispatching non-blocking sub-agent '{self.prepared.tool_name}' "
                        f"(call_id={self.prepared.tool_call_id}, depth={self.context.depth})",
                        data={
                            "tool_name": self.prepared.tool_name,
                            "call_id": self.prepared.tool_call_id,
                            "depth": self.context.depth,
                        },
                    )
                self.final_result = await self.executor._dispatch_non_blocking(
                    self.batch,
                    role=self.dispatch.role,
                    job_id_prefix=self.dispatch.job_id_prefix,
                    operation=self.dispatch.operation,
                    tool_call_id=self.prepared.tool_call_id,
                    tool_name=self.prepared.tool_name,
                    tool_args=self.tool_args,
                    filled_arguments=self.filled_arguments,
                    raw_args=self.raw_args,
                    display_metadata=self.display_metadata,
                    extra_config=self.dispatch_extra_config,
                    extra_additional_data=self.dispatch.extra_additional_data,
                )
                return

            await self._consume_runner()

        except (DelegationParked, ApprovalDispatchParked) as exc:
            _validate_parked_tool_batch(exc, self.batch, self.tool_name)
            self.batch.parked = exc

        except OperationCancelled as exc:
            await self._record_interrupted_tool_result(exc.terminal_outcome)
            return

        except Exception as e:  # noqa: BLE001 — top-level task handler, must record all errors
            logger.warning("Tool task failed", event="tool.task_failed", exc_info=True)
            await self._report_failure(e)

        except asyncio.CancelledError:
            if self.context.cancellation_token and self.context.cancellation_token.is_set():
                await self._record_interrupted_tool_result(cancelled_outcome(self.context.cancellation_token))
                return
            raise

        finally:
            if self.batch.parked is not None:
                # Its request remains open until the same job resumes from the
                # persisted wait result. No synthetic failure/result is input.
                if self.tool_llmobs_handle is not None:
                    with contextlib.suppress(Exception):
                        annotate_llmobs_span(
                            span=self.tool_llmobs_handle.span,
                            tags={**self.tool_llmobs_tags, "status": "waiting"},
                        )
                        self.tool_llmobs_handle.close()
            else:
                await self._finalize_tool_result()

    async def _persist_result(self) -> None:
        if self.context.conversation_id and self.tool_call_id and self.execution_part_started:
            try:
                if not self.dispatch_outcome.is_background_pending:
                    if self.dispatch_outcome.terminal_part_seq is None:
                        self.dispatch_outcome = self.dispatch_outcome.with_terminal_part_seq(self.context.next_seq())
                    if self.tool_call_id in self.batch.tool_request_part_seqs:
                        self.batch.tool_response_part_seqs[self.tool_call_id] = cast(
                            int, self.dispatch_outcome.terminal_part_seq
                        )
                    tool_timing_ms: dict[str, int | bool] = {
                        "before_result_cache": int(
                            ((self.tool_result_ready_time or time.perf_counter()) - self.tool_start_time) * 1000
                        ),
                        "total_before_persistence": int((time.perf_counter() - self.tool_start_time) * 1000),
                    }
                    if self.result_cache_duration_ms is not None:
                        tool_timing_ms["result_cache"] = self.result_cache_duration_ms
                        tool_timing_ms["result_cache_written"] = self.cached_summary is not None
                    # The same instant ``total_before_persistence`` measures
                    # to, in wall clock. Sent so the row's ``completed_at``
                    # is when the tool finished rather than when the outbox
                    # worker got round to applying the write.
                    tool_completed_at = utc_now_aware()
                    cached_meta: dict[str, Any] = {
                        "tool_timing_ms": tool_timing_ms,
                        "terminal_event_seq": self.dispatch_outcome.terminal_part_seq,
                        **stored_tool_results.tool_result_storage_metadata(self.dispatch_outcome.llm_result),
                    }
                    if self.dispatch_outcome.artifact_private_result:
                        cached_meta[ARTIFACT_PRIVATE_RESULT_METADATA_KEY] = True
                    if self.dispatch_outcome.terminal_outcome is not None:
                        cached_meta["terminal_outcome"] = self.dispatch_outcome.terminal_outcome
                    if self.runner_consumption_result is not None and self.runner_consumption_result.models_used:
                        cached_meta["models_used"] = self.runner_consumption_result.models_used
                        if self.runner_consumption_result.reasoning_effort is not None:
                            cached_meta["primary_reasoning_effort"] = self.runner_consumption_result.reasoning_effort
                    if self.cached_summary is not None:
                        cached_meta[CACHED_TOOL_RESULT_KEY] = self.cached_summary
                    # Outbox the write so it survives a process kill between
                    # tool completion and DB commit. Keep the live seq only
                    # as replay metadata. ``complete_execution_part_atomic``
                    # allocates the response row's storage seq at apply time,
                    # avoiding collisions with intervening durable writes.
                    completion_payload: dict[str, Any] = {
                        "part_id": build_execution_part_id(self.context.conversation_id, self.tool_call_id),
                        "output_data": (
                            # A cached declared dataset's tool_response part is the durable
                            # source ref views bind to, so it keeps every row instead of the
                            # client-bounded preview; history replays the cached profile.
                            _tool_persistence_output_data(
                                get_full_tool_result(self.dispatch_outcome.llm_result),
                                is_sub_agent=self.is_sub_agent,
                            )
                            if self.cached_summary is not None
                            and "cache_id" in self.cached_summary
                            and self.tool_name is not None
                            and dataset_declaration(self.tool_name) is not None
                            else self.dispatch_outcome.persistence_output_data
                        ),
                        "error_info": self.dispatch_outcome.persistence_error_info,
                        "status": self.dispatch_outcome.persistence_status,
                        "extra_metadata": cached_meta,
                        "completed_at": tool_completed_at.isoformat(),
                    }
                    if self.is_sub_agent and self.dispatch_outcome.persistence_status in {"failed", "cancelled"}:
                        # The stopped sub-agent's background descendants stop with it.
                        completion_payload["descendant_cancellation"] = {
                            "conversation_id": self.context.conversation_id,
                            "parent_call_id": self.tool_call_id,
                            "user_id": get_user_id(),
                        }
                    outbox_started_at = time.perf_counter()
                    try:
                        if foreground_join_is_eligible(self.context, self.batch.request_context):
                            await enqueue_outbox_and_apply(HANDLER_COMPLETE_EXECUTION_PART, completion_payload)
                        else:
                            await enqueue_outbox(HANDLER_COMPLETE_EXECUTION_PART, completion_payload)
                    finally:
                        record_outbox_enqueue_duration_metric(
                            self.context,
                            handler_name=HANDLER_COMPLETE_EXECUTION_PART,
                            started_at=outbox_started_at,
                        )
            except Exception as e:  # noqa: BLE001 — must not stall the event-queue drain
                # enqueue_outbox does a synchronous INSERT; letting a
                # SQLAlchemy/asyncpg error escape would skip tool-task
                # completion and wedge execute() until its outer timeout.
                # Settle this task, then the batch raises the failure once
                # every sibling has settled.
                logger.warning("Completing the execution part failed", event="tool.complete_part_failed", exc_info=True)
                self.finalize_error = e
                _record_context_error(self.context, "ExecutionService.complete_execution_part", e)
                self._record_batch_persistence_error("ExecutionService.complete_execution_part", e)
                if self.tool_call_id:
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
                    self.dispatch_outcome = self.dispatch_outcome.replaced_by_persistence_failure(persistence_error)
                    _mark_failed_tool_llmobs_span(self.tool_llmobs_handle, self.dispatch_outcome)
                    self.cached_summary = None
                    self.batch.tool_results[self.tool_call_id] = self.dispatch_outcome.to_batch_tool_result(
                        tool_name=self.tool_name,
                        retrieval_source=_response_part_type_for_dispatch(self.is_sub_agent),
                        cached_summary=None,
                    )
                    await self._emit_terminal_error_once(
                        Event.error(
                            call_id=self.tool_call_id,
                            error_message=persistence_error["error_message"],
                            error_type=persistence_error["error_type"],
                            parent_call_id=self.context.call_id,
                            root_call_id=self.context.root_call_id,
                            metadata=self.context.metadata,
                            seq=self.context.next_seq(),
                        )
                    )

    def _finish_observation(self) -> None:
        final_tool_result_data: dict[str, Any] = {}
        if self.tool_call_id:
            final_tool_result_data = self.dispatch_outcome.to_batch_tool_result(
                tool_name=self.tool_name,
                retrieval_source=_response_part_type_for_dispatch(self.is_sub_agent),
                cached_summary=self.cached_summary,
            )
            self.batch.tool_results[self.tool_call_id] = final_tool_result_data

        if self.tool_llmobs_handle is not None:
            try:
                annotate_llmobs_span(
                    span=self.tool_llmobs_handle.span,
                    output_data={
                        "status": self.dispatch_outcome.kind,
                        "result": self.dispatch_outcome.persistence_output_data,
                        "error": self.dispatch_outcome.persistence_error_info,
                        "tool_call_id": self.tool_call_id,
                        "tool_name": self.tool_name,
                    },
                    metrics={"duration_ms": (time.perf_counter() - self.tool_start_time) * 1000},
                    tags={**self.tool_llmobs_tags, "status": self.dispatch_outcome.kind},
                )
            except Exception as _llmobs_err:  # noqa: BLE001 — observability must never crash the tool path
                runtime_events.log_tool_llm_observation_output_failed(
                    logger, self.tool_name, type(_llmobs_err).__name__, exc_info=True
                )
            try:
                self.tool_llmobs_handle.close()
            except Exception as _llmobs_err:  # noqa: BLE001 — observability must never wedge tool completion
                logger.warning(
                    f"LLMObs span close failed ({self.tool_name}): {type(_llmobs_err).__name__}",
                    event="tool.llm_observation.close_failed",
                    data={"tool_name": self.tool_name, "error_type": type(_llmobs_err).__name__},
                    exc_info=True,
                )

    async def _prepare_call(self) -> None:
        prepared = self.executor._prepare_tool_call(self.tool_call)
        self.prepared = prepared
        self.tool_name = prepared.tool_name
        if self.tool_name == "wait_for_event" and self.batch.expected_tools != 1:
            raise ValueError("wait_for_event must be the only tool call in its turn")
        self.tool_call_id = prepared.tool_call_id
        self.raw_args = prepared.raw_args
        # Validate reserved citation references before start rows, approval,
        # queued payloads or effects. The model's raw call/history stays owned.
        self.tool_args = expand_citation_arguments(prepared.tool_args, self.batch.citation_invocation)
        if self.tool_args != prepared.tool_args:
            self.raw_args = serialize_tool_call_arguments(self.tool_args)
        self.tool_obj = prepared.tool_obj
        self.locked_arguments = prepared.locked_arguments
        self.filled_arguments = await self.executor._filled_arguments(prepared, self.tool_args)
        self.is_sub_agent = prepared.is_sub_agent
        self.sub_agent_control_field_names = prepared.sub_agent_control_field_names
        self.tool_blocking = prepared.tool_blocking
        self.display_metadata = prepared.display_metadata
        self.effective_approval = prepared.effective_approval

        _llmobs_span_kind = "agent" if self.is_sub_agent else "tool"
        _llmobs_exec_role = "sub_agent" if self.is_sub_agent else "tool"
        self.tool_llmobs_tags = build_llmobs_context_tags(
            self.context,
            executable_name=self.tool_name,
            executable_role=_llmobs_exec_role,
            request_context=self.batch.request_context,
        )
        self.tool_llmobs_handle = start_llmobs_span(
            _llmobs_span_kind,
            name=self.tool_name,
            ml_app=resolve_ml_app(self.executor.agent_name),
            session_id=self.context.conversation_id or self.context.root_call_id or self.context.call_id,
            tags=self.tool_llmobs_tags,
        )

        try:
            annotate_llmobs_span(
                span=self.tool_llmobs_handle.span,
                input_data={
                    "tool_call_id": self.tool_call_id,
                    "tool_name": self.tool_name,
                    "blocking": self.tool_blocking,
                    "arguments": self.tool_args,
                    "raw_arguments": {"length": len(self.raw_args), "present": bool(self.raw_args)},
                    "conversation_id": self.context.conversation_id,
                    "message_id": self.context.message_id,
                    "tenant_id": self.context.tenant_id,
                    "user_id": self.context.user_id,
                },
                tags={**self.tool_llmobs_tags, "tool.blocking": str(self.tool_blocking).lower()},
            )
        except Exception as _llmobs_err:  # noqa: BLE001 — observability must never crash the tool path
            runtime_events.log_tool_llm_observation_input_failed(
                logger, self.tool_name, type(_llmobs_err).__name__, exc_info=True
            )

        # Resolve sub-agent-vs-tool dispatch constants once. The non-blocking
        # start event surfaces ``require_approval`` for approval-gated
        # executables; tools and sub-agents gate execution in the worker.

        self.saved_mock = (
            find_tool_mock(
                self.batch.request_context.eval_tool_mocks if self.batch.request_context is not None else [],
                self.tool_obj,
            )
            if self.tool_obj is not None and not self.is_sub_agent
            else None
        )
        dispatch_extra_additional_data: dict[str, Any] | None = (
            {"mocked": True} if self.saved_mock is not None else None
        )
        if (
            not self.tool_blocking
            and self.tool_obj is not None
            and self.effective_approval
            and self.effective_approval.enabled
            and self.saved_mock is None
        ):
            dispatch_extra_additional_data = {"require_approval": True}
        self.dispatch = _DispatchDescriptor(
            role="sub_agent" if self.is_sub_agent else "tool",
            job_id_prefix=job_identity.SUB_AGENT_ASYNC_JOB_ID_PREFIX
            if self.is_sub_agent
            else job_identity.TOOL_ASYNC_JOB_ID_PREFIX,
            operation="sub_agent_async" if self.is_sub_agent else "tool_async",
            extra_additional_data=dispatch_extra_additional_data,
        )

        # Resume a non-blocking job already on the job store before writing
        # any execution rows, so a replayed turn does not duplicate the

    async def _start_execution(self) -> None:
        # Record execution start in database
        if self.context.conversation_id:
            try:
                self.tool_request_seq = self.context.next_seq()
                self.batch.tool_request_part_seqs[self.prepared.tool_call_id] = self.tool_request_seq
                part_type = _request_part_type_for_dispatch(self.is_sub_agent)
                request_extra_metadata = _tool_request_extra_metadata(
                    self.batch, self.prepared.tool_call_id, self.saved_mock, self.filled_arguments
                )
                if not self.is_sub_agent:
                    request_extra_metadata = {
                        **(request_extra_metadata or {}),
                        "tool_replay_policy": self.tool_obj.side_effects,
                    }
                self.execution_started_at = utc_now_aware()
                self._start_part_coro = asyncio.create_task(
                    ExecutionService.start_execution_part(
                        call_id=self.prepared.tool_call_id,
                        conversation_id=self.context.conversation_id,
                        tool_name=self.prepared.tool_name,
                        part_type=part_type,
                        input_data=self.tool_args,
                        parent_call_id=self.context.call_id,
                        root_call_id=self.context.root_call_id,
                        display_metadata=self.display_metadata,
                        seq=self.tool_request_seq,
                        status="queued" if not self.tool_blocking else "running",
                        extra_metadata=request_extra_metadata,
                    ),
                    name=f"start_execution_part_{self.prepared.tool_call_id}",
                )
            except Exception as e:  # noqa: BLE001 — recorded, then dispatch fails closed
                _record_context_error(self.context, "ExecutionService.start_execution_part", e)
                raise

        eval_environment = (
            self.batch.request_context.eval_environment if self.batch.request_context is not None else None
        )
        if eval_environment is not None:
            require_eval_environment_tool_available(
                eval_environment=eval_environment,
                tool_name=self.prepared.tool_name,
                arguments=self.tool_args,
            )

        if (
            self.is_sub_agent
            and self.executor._require_sub_agent_id(self.tool_obj, self.prepared.tool_name)
            in self.batch.unavailable_sub_agent_ids
        ):
            raise self.executor._unavailable_sub_agent_error(
                self.prepared.tool_name, self.batch.unavailable_sub_agent_ids
            )

        # Check for cancellation before executing the tool
        if self.context.cancellation_token and self.context.cancellation_token.is_set():
            raise OperationCancelled(self.prepared.tool_call_id, cancellation_token=self.context.cancellation_token)

        # The durable request row is the dispatch boundary (a failed-turn
        # retry reads it to know an action may have run), so no tool or
        # sub-agent, blocking or background, starts until it is written.
        if self.context.conversation_id:
            if self._start_part_coro is not None and self.batch.trace_parent_call_id is not None:
                async with _dispatch_child_phase(
                    context=self.context,
                    parent_call_id=self.batch.trace_parent_call_id,
                    emit=self._emit_trace_phase,
                    name="start_execution_part",
                    label="Start execution part",
                    input_data={"tool_name": self.prepared.tool_name, "tool_call_id": self.prepared.tool_call_id},
                ):
                    await self._await_tool_start(raise_on_error=True)
            else:
                await self._await_tool_start(raise_on_error=True)

    async def _prepare_runner(self) -> None:
        self.sub_agent_approval_terminal_event = None
        if self.tool_blocking and self.is_sub_agent:
            self.sub_agent_approval_terminal_event = await self._handle_sub_agent_approval_if_needed(
                self.prepared.tool_name, self.prepared.tool_call_id
            )
            if "blocking" in self.sub_agent_control_field_names:
                self.tool_args["blocking"] = self.tool_blocking
            self.raw_args = json.dumps(self.tool_args, ensure_ascii=False)
            if self.sub_agent_approval_terminal_event is not None:
                self.final_result = self.sub_agent_approval_terminal_event.content.get("result")
                self.terminal_event_seen = True
                self.terminal_end_seen = True
                self.terminal_part_seq = self.sub_agent_approval_terminal_event.seq
                self.terminal_outcome = (
                    (self.sub_agent_approval_terminal_event.metadata.additional_data or {}).get("terminal_outcome")
                    if self.sub_agent_approval_terminal_event.metadata is not None
                    else None
                )
                await self.batch.event_queue.put(self.sub_agent_approval_terminal_event)

        # Sub-agents share the tool_manager registry; dispatch through their
        # own runner so lifecycle emission is single-sourced. Each branch
        # yields one ``make_runner`` factory and one background-job
        # ``extra_config`` payload, then a single non-blocking dispatch path
        # and a single in-process runner path consume them below.
        if self.is_sub_agent and self.sub_agent_approval_terminal_event is None:
            setup_phase_events: list[Event] = []
            try:
                async with _dispatch_child_phase(
                    context=self.context,
                    parent_call_id=self.batch.trace_parent_call_id,
                    emit=setup_phase_events.append,
                    name="prepare_sub_agent",
                    label="Prepare sub-agent",
                    input_data={"tool_name": self.prepared.tool_name, "tool_call_id": self.prepared.tool_call_id},
                ) as setup_span:
                    (
                        self.make_runner,
                        self.dispatch_extra_config,
                        self.sub_agent_setup_task,
                    ) = await self.executor._build_sub_agent_runner(
                        self.batch,
                        sub_agent=self.tool_obj,
                        tool_name=self.prepared.tool_name,
                        tool_call_id=self.prepared.tool_call_id,
                        raw_args=self.raw_args,
                        tool_args=self.tool_args,
                        sub_agent_control_field_names=self.sub_agent_control_field_names,
                        start_part_coro=self._start_part_coro,
                        execution_part_started=self.execution_part_started,
                        execution_started_at=self.execution_started_at,
                    )
                    setup_span.result["history_message_count"] = len(
                        self.dispatch_extra_config.get("scoped_history", [])
                    )
                    await self._await_sub_agent_setup(raise_on_error=True)
            finally:
                for setup_phase_event in setup_phase_events:
                    with contextlib.suppress(asyncio.QueueFull):
                        self.batch.event_queue.put_nowait(setup_phase_event)
            if self.effective_approval and self.effective_approval.enabled:
                self.dispatch_extra_config["approval_config"] = self.effective_approval.model_dump(mode="json")
        elif not self.is_sub_agent and self.tool_obj is not None:
            self.make_runner, self.dispatch_extra_config = await self.executor._build_tool_runner(
                self.batch,
                tool_obj=self.tool_obj,
                tool_name=self.prepared.tool_name,
                tool_call_id=self.prepared.tool_call_id,
                raw_args=self.raw_args,
                locked_arguments=self.locked_arguments,
                filled_arguments=self.filled_arguments,
                execution_started_at=self.execution_started_at,
            )
        elif self.sub_agent_approval_terminal_event is None:
            raise ValueError(f"Unknown tool or sub-agent: {self.prepared.tool_name}")

    async def _consume_runner(self) -> None:
        # Blocking: build the in-process runner. Sub-agent setup writes were
        # awaited while preparing the runner, before it can stream.
        self.runner = None if self.sub_agent_approval_terminal_event is not None else self.make_runner()
        if self.runner is not None:
            _event_timeout = (
                _execution_timeout_seconds(
                    self.executor.tool_manager, self.prepared.tool_name, self.tool_obj, float(DEFAULT_TOOL_TIMEOUT)
                )
                + settings.TOOL_CONCURRENCY_WAIT_SECONDS
                + 30
            )
            # An agent can be silent while its descendant waits for tool
            # capacity. Both agent and tool watchdogs allow that wait.
            emit_synthetic_progress = not self.context.verbose and not _has_declared_progress(
                self.tool_obj,
                is_sub_agent=self.is_sub_agent,
            )
            consume_kwargs = {
                "runner": self.runner,
                "context": self.context,
                "event_queue": self.batch.event_queue,
                "tool_obj": self.tool_obj,
                "tool_name": self.prepared.tool_name,
                "tool_call_id": self.prepared.tool_call_id,
                "is_sub_agent": self.is_sub_agent,
                "display_metadata": self.display_metadata,
                "emit_synthetic_progress": emit_synthetic_progress,
                "event_timeout": _event_timeout,
                "persist_foreground_interaction": self.executor._persist_foreground_interaction,
                "tool_request_seq": self.tool_request_seq,
            }
            if self.is_sub_agent and self.batch.trace_parent_call_id is not None:
                self.runner_start_phase = TracePhase.start(
                    self.context,
                    "start_sub_agent_execution",
                    "Start sub-agent execution",
                    input_data={"tool_name": self.prepared.tool_name, "tool_call_id": self.prepared.tool_call_id},
                    parent_call_id=self.batch.trace_parent_call_id,
                )
                self._emit_trace_phase(self.runner_start_phase.start_event())
                consume_kwargs["runner_start_phase"] = self.runner_start_phase
            if self.is_sub_agent:
                child_id = self.executor._require_sub_agent_id(self.tool_obj, self.prepared.tool_name)
                execution_guard_context = self.executor._build_sub_agent_execution_guard(child_id)
                if execution_guard_context is None:
                    self.runner_consumption_result = await _consume_runner_events(**consume_kwargs)
                else:
                    async with execution_guard_context:
                        self.runner_consumption_result = await _consume_runner_events(**consume_kwargs)
            else:
                self.runner_consumption_result = await _consume_runner_events(**consume_kwargs)
            self.final_result = self.runner_consumption_result.final_result
            self.terminal_part_seq = self.runner_consumption_result.terminal_part_seq
            self.terminal_event_seen = self.runner_consumption_result.terminal_event_seen
            self.terminal_end_seen = self.runner_consumption_result.terminal_end_seen
            self.terminal_error_seen = self.runner_consumption_result.terminal_error_seen
            self.terminal_outcome = self.runner_consumption_result.terminal_outcome
            if self.runner_consumption_result.terminal_error_forwarded:
                self.terminal_error_emitted = True
            self.emit_synthetic_terminal_progress = emit_synthetic_progress

        self.tool_result_ready_time = time.perf_counter()

    async def _report_failure(self, e: Exception) -> None:
        self.tool_result_ready_time = time.perf_counter()
        safe_call_id = self.tool_call_id or self.context.call_id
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
        self.final_result = error_result
        self.terminal_outcome = error_terminal_outcome
        self.terminal_error_seen = True
        self.terminal_event_seen = True

        if (
            self.tool_call_id
            and not self.context.verbose
            and not _has_declared_progress(self.tool_obj, is_sub_agent=self.is_sub_agent)
        ):
            self.emit_synthetic_terminal_progress = True

        self.terminal_part_seq = self.context.next_seq()
        error_event = Event.error(
            call_id=safe_call_id,
            error_message=error_result["error_message"],
            error_type=error_result["error_type"],
            parent_call_id=self.context.call_id,
            root_call_id=self.context.root_call_id,
            metadata=(
                (self.context.metadata or EventMetadata(content_type="json")).with_terminal_outcome(
                    error_terminal_outcome,
                    execution_status="failed",
                )
                if error_terminal_outcome is not None
                else self.context.metadata
            ),
            seq=self.terminal_part_seq,
            details=safe_mcp_details,
        )
        await self._emit_terminal_error_once(error_event)

    async def _emit_terminal_error_once(self, event: Event) -> None:
        # A single call_id must yield at most one terminal ERROR. Both the
        # ``except Exception`` handler and the outbox-failure path (reached via
        # the ``finally`` after that same handler) can fire for one tool, which
        # would otherwise strand the client with two competing terminals.
        if self.terminal_error_emitted:
            return
        self.terminal_error_emitted = True
        await self.batch.event_queue.put(event)

    def _record_batch_persistence_error(self, operation: str, exc: BaseException) -> ToolExecutionPersistenceError:
        error = ToolExecutionPersistenceError(self.tool_call_id or self.context.call_id, operation)
        error.__cause__ = exc
        if self.batch.persistence_error is None:
            self.batch.persistence_error = error
        return error

    async def _await_sub_agent_setup(self, *, raise_on_error: bool = False) -> None:
        if self.sub_agent_setup_task is None:
            return
        setup_errors: list[tuple[str, BaseException]] = []
        try:
            setup_start_ok, setup_errors = await self.sub_agent_setup_task
            self.execution_part_started = self.execution_part_started or setup_start_ok
            for operation, error in setup_errors:
                _record_context_error(self.context, operation, error)
        except Exception as e:  # noqa: BLE001 — setup writes must not wedge queue finalization
            logger.warning("Sub-agent deferred DB setup failed", event="tool.sub_agent_setup_failed", exc_info=True)
            _record_context_error(self.context, "sub-agent deferred DB setup", e)
            setup_errors = [("sub-agent deferred DB setup", e)]
        finally:
            self.sub_agent_setup_task = None
            self._start_part_coro = None
        if setup_errors:
            self._record_batch_persistence_error(setup_errors[0][0], setup_errors[0][1])
        if setup_errors and raise_on_error:
            raise SubAgentSetupPersistenceError([operation for operation, _error in setup_errors]) from (
                setup_errors[0][1]
            )

    async def _handle_sub_agent_approval_if_needed(self, tool_name: str, tool_call_id: str) -> Event | None:
        if not (
            self.is_sub_agent
            and self.tool_obj is not None
            and self.effective_approval
            and self.effective_approval.enabled
        ):
            return None
        async for approval_event in handle_executable_approval_workflow(
            tool_id=getattr(self.tool_obj, "id", tool_name),
            tool_name=tool_name,
            arguments=self.tool_args,
            description=getattr(self.tool_obj, "description", None),
            approval_config=self.effective_approval,
            context=self.context,
            agent_name=self.executor.agent_name,
            interactive=ToolRuntimeSnapshot.from_request_context(self.batch.request_context).client.interactive,
            display_metadata=self.display_metadata,
            validate_modified_arguments=lambda updated: _validate_sub_agent_modified_arguments(
                self.tool_obj,
                tool_name,
                updated,
            ),
            on_approved=self.executor._build_sub_agent_execution_recheck(
                self.executor._require_sub_agent_id(self.tool_obj, tool_name)
            ),
            call_id=tool_call_id,
            parent_call_id=self.context.call_id,
            root_call_id=self.context.root_call_id,
            unattended=self.batch.request_context is not None and self.batch.request_context.automated,
        ):
            if self.context.conversation_id:
                self.executor._persist_foreground_interaction(approval_event, self.context)
            await self.batch.event_queue.put(approval_event)
            terminal_event = approval_terminal_event_from_event(
                approval_event,
                call_id=tool_call_id,
                parent_call_id=self.context.call_id,
                root_call_id=self.context.root_call_id,
                metadata=self.context.metadata,
                seq=self.context.next_seq(),
            )
            if terminal_event is not None:
                return terminal_event
        return None

    async def _await_tool_start(self, *, raise_on_error: bool = False) -> None:
        if self._start_part_coro is None:
            return
        try:
            await self._start_part_coro
            self.execution_part_started = True
        except Exception as e:  # noqa: BLE001 — raised here or by the batch once every task settles
            _record_context_error(self.context, "ExecutionService.start_execution_part", e)
            error = self._record_batch_persistence_error("ExecutionService.start_execution_part", e)
            if raise_on_error:
                raise error from e
        finally:
            self._start_part_coro = None

    def _emit_trace_phase(self, event: Event) -> None:
        with contextlib.suppress(asyncio.QueueFull):
            self.batch.event_queue.put_nowait(event)
        if event.type == EventType.END:
            queue_trace_phase_persistence(self.context, event)

    def _start_tool_result_finalize_phase(self) -> None:
        if (
            self.batch.trace_parent_call_id is None
            or self.tool_result_finalize_phase is not None
            or self.tool_result_ready_time is None
        ):
            return
        self.tool_result_finalize_phase = TracePhase.start(
            self.context,
            "finalize_tool_result",
            "Finalize tool result",
            parent_call_id=self.tool_call_id,
            input_data={"tool_name": self.tool_name, "tool_call_id": self.tool_call_id},
        )
        self._emit_trace_phase(self.tool_result_finalize_phase.start_event())

    async def _record_interrupted_tool_result(self, outcome: str) -> None:

        already_emitted_terminal = self.terminal_event_seen or (
            self.runner_consumption_result is not None and self.runner_consumption_result.terminal_event_seen
        )
        if already_emitted_terminal:
            return
        safe_call_id = self.tool_call_id or self.context.call_id
        self.terminal_outcome = outcome
        self.final_result = _interrupted_tool_result(outcome)
        self.terminal_event_seen = True
        self.terminal_end_seen = True
        self.terminal_part_seq = self.context.next_seq()
        await self.batch.event_queue.put(
            Event.end(
                call_id=safe_call_id,
                result=self.final_result,
                parent_call_id=self.context.call_id,
                root_call_id=self.context.root_call_id,
                metadata=(self.context.metadata or EventMetadata(content_type="json"))
                .with_content_type("json")
                .with_terminal_outcome(outcome, execution_status=self.final_result["status"]),
                seq=self.terminal_part_seq,
            )
        )

    async def _finalize_tool_result(self) -> None:

        empty_output_marker = self.terminal_end_seen and self.final_result is None
        self.dispatch_outcome = _normalize_terminal_tool_dispatch_outcome(
            tool_name=self.tool_name,
            result=self.final_result,
            is_sub_agent=self.is_sub_agent,
            terminal_event_seen=self.terminal_event_seen,
            terminal_end_seen=self.terminal_end_seen,
            terminal_error_seen=self.terminal_error_seen,
            terminal_outcome=self.terminal_outcome,
            terminal_part_seq=self.terminal_part_seq,
        )
        # Mark an already-settled failure before any cache, setup, or
        # persistence await can be interrupted by cancellation.
        _mark_failed_tool_llmobs_span(self.tool_llmobs_handle, self.dispatch_outcome)

        self.finalize_error: BaseException | None = None
        try:
            self._start_tool_result_finalize_phase()

            self.cached_summary = None
            if self.tool_call_id:
                self.batch.tool_results[self.tool_call_id] = self.dispatch_outcome.to_batch_tool_result(
                    tool_name=self.tool_name,
                    retrieval_source=_response_part_type_for_dispatch(self.is_sub_agent),
                    cached_summary=None,
                )
            cache_mode = getattr(self.tool_obj, "cache", "never") if self.tool_obj is not None else "never"
            if (
                self.dispatch_outcome.kind == "completed"
                and isinstance(self.dispatch_outcome.llm_result, dict)
                and not empty_output_marker
                and self.tool_name is not None
                and self.tool_call_id is not None
                and cache_mode != "never"
                and self.saved_mock is None
            ):
                self.cached_summary, self.result_cache_duration_ms = await _cache_tool_result(
                    self.dispatch_outcome.llm_result,
                    tool_name=self.tool_name,
                    tool_call_id=self.tool_call_id,
                    conversation_id=self.context.conversation_id,
                    mode=cache_mode,
                    context=self.context,
                    event_queue=self.batch.event_queue,
                    parent_call_id=self.tool_result_finalize_phase.call_id if self.tool_result_finalize_phase else None,
                )
                self.batch.tool_results[self.tool_call_id] = self.dispatch_outcome.to_batch_tool_result(
                    tool_name=self.tool_name,
                    retrieval_source=_response_part_type_for_dispatch(self.is_sub_agent),
                    cached_summary=self.cached_summary,
                )

            # Synthetic progress is a live projection of the execution terminal,
            # not of the later durability attempt. Preserve the public SSE order:
            # a completed tool may subsequently emit ToolPersistenceError while
            # its LLM-visible result is replaced below.
            if self.emit_synthetic_terminal_progress and self.tool_call_id:
                progress_phase, progress_status = self.dispatch_outcome.progress_projection
                await self.batch.event_queue.put(
                    _synthetic_progress_event(
                        context=self.context,
                        tool_call_id=self.tool_call_id,
                        tool_name=self.tool_name or "<unknown>",
                        phase=progress_phase,
                        status=progress_status,
                        display_metadata=self.display_metadata,
                    )
                )

            await self._await_sub_agent_setup()
            await self._await_tool_start()

            await self._persist_result()

            self._finish_observation()
        except BaseException as exc:
            self.finalize_error = exc
            if not isinstance(exc, (OperationCancelled, asyncio.CancelledError, GeneratorExit)):
                mark_llmobs_span_error(
                    span=self.tool_llmobs_handle.span if self.tool_llmobs_handle is not None else None,
                    error_type=str(getattr(exc, "error_type", None) or type(exc).__name__),
                    error_message=str(getattr(exc, "error_message", None) or str(exc)),
                )
            if self.tool_llmobs_handle is not None:
                with contextlib.suppress(Exception):
                    self.tool_llmobs_handle.close()
            raise
        finally:
            if self.tool_result_finalize_phase is not None:
                finalize_end = self.tool_result_finalize_phase.end_event(
                    self.context,
                    result={"status": self.dispatch_outcome.kind},
                    success=self.finalize_error is None,
                    error_type=type(self.finalize_error).__name__ if self.finalize_error else None,
                    error_message=str(self.finalize_error) if self.finalize_error else None,
                )
                self._emit_trace_phase(finalize_end)
                self.tool_result_finalize_phase = None
