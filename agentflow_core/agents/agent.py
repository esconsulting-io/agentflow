"""
Agent base class with tool management, sub-agent support, and LLM integration.

All execution follows the Executable protocol (run() → _do() → events).
AgentRunMixin prepares the run and hands it to TurnLoopMixin. Each iteration
uses TurnSteps to call the model, dispatch tools or persist a final response.
The default model step here consumes ModelStreamMixin.chat and checkpoints
partial text. TurnResponseMixin assesses the candidate and writes the transcript.
"""

import asyncio
from collections import OrderedDict
from collections.abc import AsyncGenerator, Awaitable
import contextlib
from copy import copy
import dataclasses
from datetime import datetime
from functools import cached_property
import sys
import time
from types import SimpleNamespace
from typing import Any, ClassVar, cast

from agentflow_core.agent_catalog.access import can_access_agent
from agentflow_core.agent_chat_error_classifier import GENERATED_CONTENT_FAILURE_USER_MESSAGE
from agentflow_core.agent_request_options import validate_selected_tools
from agentflow_core.agents import response_write_fences as standalone_writer
from agentflow_core.agents._models import (
    ChatTurnResult,
    RuntimeContextInvariants,
    _RunState,
)
from agentflow_core.agents._prompt_mixin import PromptMixin
from agentflow_core.agents._streamed_tool_calls_mixin import StreamedToolCallsMixin
from agentflow_core.agents._turn_tools_mixin import TurnToolsMixin
from agentflow_core.agents.agent_factory import AgentFactory
from agentflow_core.agents.agent_run import AgentRunMixin
from agentflow_core.agents.conversation_memory import ConversationMemoryManager
from agentflow_core.agents.durable_text_outcome import early_exit_terminal_state
from agentflow_core.agents.model_stream import ModelStreamMixin
from agentflow_core.agents.response_write_fences import bind_response_root
from agentflow_core.agents.sub_agent_intake import close_sub_agent_intake_in_session, sub_agent_intake_closed
from agentflow_core.agents.tool_dispatch import _record_context_error
from agentflow_core.agents.turn_diagnostics import _dispatch_trace_phase_completion, _exception_error_fields
from agentflow_core.agents.turn_loop import TurnLoopMixin
from agentflow_core.agents.turn_response import TurnResponseMixin, _segment_part_id
from agentflow_core.agents.turn_steps import (
    ModelTurnRequest,
    ModelTurnStream,
    TurnSteps,
)
from agentflow_core.artifacts import Artifact, is_llm_authored_artifact_type
from agentflow_core.artifacts.markers import ARTIFACT_MARKER_TAG_PATTERN
from agentflow_core.batch.child_notice_receipts import pending_root_child_notices
from agentflow_core.catalog.agent_tool_assignment_service import run_tool_fingerprint
from agentflow_core.chat_runs import agent_chat_runtime
from agentflow_core.chat_runs.agent_chat_runtime import derive_run_status_from_events
from agentflow_core.citations.authority import CitationAuthority
from agentflow_core.citations.egress import CitationInvocation
from agentflow_core.citations.keys import CITATION_AUTHORITY_METADATA_KEY
from agentflow_core.config.settings import DEFAULT_LLM_TIMEOUT
from agentflow_core.context.message_roles import (
    INJECTED_CONTINUATION_KEY,
    PENDING_ARTIFACT_CORRECTION_KEY,
    MessageRole,
)
from agentflow_core.context.tool_context import (
    get_auth_principal,
    get_runtime_resources,
    get_skills,
    get_tools,
    get_user_id,
    is_goal_mode_active,
    set_runtime_resources,
)
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.conversations.history_rebuilder import stamp_user_message
from agentflow_core.conversations.system_events import persist_built_system_event
from agentflow_core.database import response_write_fences
from agentflow_core.database.base import ArtifactData, ConversationPartData
from agentflow_core.database.connection import get_database, tenant_write_scope
from agentflow_core.database.job_control.job_claim import current_job_claim, lock_processing_claim_in_session
from agentflow_core.database.job_control.job_identity import sub_agent_async_job_id
from agentflow_core.database.job_control.root_turn_authority import (
    RootTurnAuthorityUnavailable,
    recording_own_cancellation,
)
from agentflow_core.evals.dispatcher import eval_environment_available_tools
from agentflow_core.evals.tool_behavior import blocks_live_tool, find_tool_mock
from agentflow_core.execution.approval_dispatch import ApprovalDispatchParked
from agentflow_core.execution.executable import Executable
from agentflow_core.execution.recording import ExecutionService
from agentflow_core.execution.response_policy import ReplyStream
from agentflow_core.execution.runtime_context import AgentInvocationMode, RuntimeContext
from agentflow_core.execution.scoped_runtime import (
    executable_is_enabled_by_runtime_decisions,
    runtime_resource_decisions,
    runtime_resource_is_enabled,
)
from agentflow_core.execution.trace_phases import (
    EnclosingTracePhase,
    TracePhase,
    completed_phase_events,
)
from agentflow_core.execution_contract import (
    HANDLER_RECORD_AGENT_TEXT_SEGMENT,
    ExecutionType,
    RootTurnAuthorityLost,
)
from agentflow_core.installation import contributions
from agentflow_core.knowledge.catalog import KnowledgeBaseCatalogEntry, list_knowledge_bases
from agentflow_core.knowledge.runtime_scope import runtime_principal_can_read_knowledge_base
from agentflow_core.knowledge.tool_access import KB_RETRIEVAL_TOOL_NAMES
from agentflow_core.live_content import get_live_stream_content_type
from agentflow_core.llm.litellm_service import (
    LiteLLMService,
    LLMProtocolError,
    get_llm_service,
)
from agentflow_core.llm.memory_config import MemoryConfig
from agentflow_core.llm.tenant_resolution import ResolvedTenantModel
from agentflow_core.mcp.service import McpService
from agentflow_core.memory_policy import MEMORY_TOOL_NAMES
from agentflow_core.model_requests.message_seq import SEQ_KEY, message_seq
from agentflow_core.models.agent_models import AgentAccess, AgentConfig
from agentflow_core.models.call_overrides import LLMCallOverrides
from agentflow_core.models.executable import (
    RESULT_SEGMENT_BOUNDARY_KEY,
    RESULT_SEGMENT_DISCARD_KEY,
    Event,
    EventMetadata,
    EventType,
    ExecutionContext,
    adopt_owned_seq_block,
    is_reasoning_content_type,
)
from agentflow_core.models.system_events import (
    ROOT_MID_TURN_DELIVERY_TRIGGER_TYPES,
    SystemEventKind,
    build_system_event,
)
from agentflow_core.observability import runtime_events
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.observability.usage_context import get_agent_id, get_agent_name, set_agent_id, set_agent_name
from agentflow_core.outbox.outbox_latency import record_outbox_enqueue_duration_metric
from agentflow_core.outbox_service import enqueue_outbox_and_apply
from agentflow_core.resource_catalog import RuntimeResourceCatalog
from agentflow_core.runtime_resources import composition as resource_composition
from agentflow_core.runtime_resources.artifacts import list_runtime_artifacts
from agentflow_core.runtime_resources.dependencies import ResourceGraph, resource_closure
from agentflow_core.runtime_resources.skills import list_runtime_skills
from agentflow_core.security.redaction import redact_text
from agentflow_core.skills import Skill
from agentflow_core.tenant_models.tenant_llm_service import install_model_resolution
from agentflow_core.tool_catalog import MCP_RESOURCE_TOOL_NAMES, SYSTEM_TOOL_SOURCE, TOOL_COMPANIONS
from agentflow_core.tools import foreground_approvals, run_tool_catalog
from agentflow_core.tools.chat_only import chat_only_tool_is_allowed, chat_only_tool_limit_applies
from agentflow_core.tools.mcp_runtime import McpTool
from agentflow_core.tools.registry import tool_registry
from agentflow_core.tools.run_tool_catalog import run_tool_names
from agentflow_core.tools.tool import (
    TOOL_RUNTIME_VISIBILITY_DIRECT_ONLY,
    TOOL_RUNTIME_VISIBILITY_GOAL_MODE,
    Tool,
)
from agentflow_core.tools.tool_manager import ToolManager
from agentflow_core.utils.async_tasks import await_cancellation_safe, fire_and_forget
from agentflow_core.utils.datetime_utils import iso_or_none, utc_now_aware
from agentflow_core.utils.invariants import present
from agentflow_core.utils.kwargs_utils import build_call_id

install_model_resolution()

logger = get_logger()


DURABLE_TEXT_CHECKPOINT_MIN_CHARS = 256
# Throttle conversation-row locks during streaming. The terminal checkpoint flushes any remaining text.
DURABLE_TEXT_CHECKPOINT_MIN_INTERVAL_SECONDS = 1.0


class AgentStreamEventError(RuntimeError):
    """Raised when a child LLM stream emits a typed error event."""

    def __init__(self, error_type: str, error_message: str) -> None:
        self.error_type = error_type
        self.error_message = error_message
        super().__init__(f"{error_type}: {error_message}")


@dataclasses.dataclass(frozen=True, slots=True)
class AgentDefinition:
    """Code-owned access policy that ``@agent`` declares for an agent class: who may list and run it."""

    access: AgentAccess


class Agent(
    ModelStreamMixin,
    AgentRunMixin,
    TurnResponseMixin,
    TurnLoopMixin,
    PromptMixin,
    StreamedToolCallsMixin,
    TurnToolsMixin,
    Executable,
):
    """
    Agent with tool management, sub-agent delegation, and LLM conversation.

    Configuration is managed through AgentConfig, which can come from:
    - Decorators (@agent, @sub_agent) - stored as class._agent_config
    - Constructor arguments - merged with class config
    - Database records (via AgentFactory)
    """

    # Opt in on a concrete implementation when a database-configured clone
    # can reproduce its behavior without the implementation class.
    configuration_cloneable: ClassVar[bool] = False

    _agent_config: ClassVar[AgentConfig | None] = None
    _agent_definition: ClassVar[AgentDefinition] = AgentDefinition(access="everyone")

    def _turn_status_event(
        self, context: ExecutionContext, content: dict[str, Any], *, seq: int | None = None
    ) -> Event:
        if context.conversation_id is not None:
            content["conversation_id"] = context.conversation_id
        return Event(
            type=EventType.REFINEMENT,
            call_id=context.call_id,
            parent_call_id=context.parent_call_id,
            root_call_id=context.root_call_id,
            content=content,
            metadata=EventMetadata(
                content_type="json",
                show_in_timeline=False,
                additional_data=content,
            ),
            seq=context.next_seq() if seq is None else seq,
        )

    def __init__(
        self,
        config: AgentConfig | None = None,
        name: str | None = None,
        description: str | None = None,
        icon: str | None = None,
        llm_service: Any | None = None,
        llm_config: dict[str, Any] | None = None,
        voice: str | None = None,
        style: str | None = None,
        verbosity: str | None = None,
        max_turns: int | None = None,
        keep_messages: int | None = None,
        enable_metrics: bool = True,
        turn_steps: TurnSteps | None = None,
        **config_overrides,
    ):
        """
        Initialize the Agent.

        Configuration is merged from multiple sources (highest to lowest priority):
        1. Constructor kwargs
        2. Class-level config from @agent/@sub_agent decorator
        3. AgentConfig defaults

        Args:
            name: Agent name (uses class name if not provided)
            description: Agent description
            icon: Optional icon for UI
            llm_service: LLM service for conversation
            llm_config: LLM configuration (model, temperature, max_tokens, etc.)
            voice: Default response voice for this agent
            style: Default response structure for this agent
            verbosity: Default response length/detail level for this agent
            max_turns: Maximum conversation turns before stopping
            keep_messages: Maximum number of recent user messages a compaction
                handoff carries verbatim
            enable_metrics: Persist execution metrics for this agent.
            turn_steps: Observes or replaces the model call, tool dispatch and
                final transcript write of each turn (see ``framework.agents.turn_steps``).
                Omitted, every step runs the built-in implementation.
            **config_overrides: Additional configuration overrides
        """
        # Get class-level config from decorator (if any)
        class_config = getattr(self.__class__, "_agent_config", None)

        named_params: dict[str, Any] = {
            "name": name,
            "description": description,
            "icon": icon,
            "llm_config": llm_config,
            "voice": voice,
            "style": style,
            "verbosity": verbosity,
            "max_turns": max_turns,
            "keep_messages": keep_messages,
        }
        kwargs_config: dict[str, Any] = {k: v for k, v in named_params.items() if v is not None}
        for k, v in config_overrides.items():
            if v is not None:
                kwargs_config[k] = v

        # Use class name as default only when name is absent across all inputs.
        # Explicit config from DB must remain authoritative.
        has_name_in_override_config = bool(config and config.name)
        if (
            "name" not in kwargs_config
            and (class_config is None or not class_config.name)
            and not has_name_in_override_config
        ):
            kwargs_config["name"] = self.__class__.__name__

        # Merge configurations: class_config < explicit config < kwargs_config
        self.config = AgentConfig.merge(class_config, config, **kwargs_config)

        # Initialize Executable with resolved config values
        super().__init__(
            name=self.config.name,
            description=self.config.description,
            label=self.config.label,
            icon=self.config.icon,
            enable_metrics=enable_metrics,
        )

        self._llm_timeout = DEFAULT_LLM_TIMEOUT
        self._llm_service = llm_service
        self._turn_steps = turn_steps if turn_steps is not None else TurnSteps()
        self._initialized = False
        # Prompt-config driven toggle for runtime datetime injection.
        # Cached to avoid repeated prompt-config store reads.
        # Sub-agents live in the unified ``tool_manager`` registry alongside
        # tools (discriminated by ``entry.role == ExecutionType.SUB_AGENT``).
        # There is no parallel ``_sub_agents`` dict — ``sub_agents`` is a
        # property view projected over the tool manager.
        self._db_agent_id: str | None = None
        self._tool_assignment_agent_id: str | None = None
        self._tool_assignment_policy_fingerprints: dict[str, str] | None = None
        # Coordination tools a tool-inheriting worker holds through its own
        # assignment rows; they are rechecked against ``_db_agent_id``.
        self._own_assignment_tool_names: frozenset[str] = frozenset()
        # Run-only Standard tool candidates bound by ``with_runtime_tool_catalog``;
        # ``None`` on every agent that is not such a per-run fork.
        self._run_tool_candidates: dict[str, Any] | None = None
        self._run_tool_fingerprints: dict[str, str] = {}
        # Exact active DB assignment names captured when this runtime was built.
        # Registry cache hits compare this snapshot with the live DB before reuse.
        self._active_tool_assignment_names: frozenset[str] = frozenset()
        self._active_tool_policy_fingerprints: dict[str, str] | None = None
        self._active_agent_updated_at: str | None = None
        self._active_sub_agent_fingerprints: dict[str, str] | None = None
        self._unloadable_tool_count = 0
        self._active_available_tool_names: frozenset[str] = frozenset()
        # Includes unavailable tools so a newly configured integration also
        # invalidates the runtime. Catalog fingerprints validate these definitions
        # before cached-runtime availability checks reuse them.
        self._integration_dependent_tools: tuple[Tool, ...] = ()
        self._active_available_sub_agent_ids: frozenset[str] = frozenset()
        self._sub_agent_ids: list[str] = []
        self._sub_agents_cache: OrderedDict[str, Agent] = OrderedDict()
        self._sub_agent_load_locks: dict[str, asyncio.Lock] = {}
        self._registered_knowledge_bases: list[str] = []

    @property
    def role(self) -> ExecutionType:
        """Agents have AGENT role."""
        return ExecutionType.AGENT

    def _ensure_initialized(self) -> None:
        """Ensure agent is fully initialized before use, but don't require LLM service for basic operations."""
        if not self._initialized:
            # Force construction of the ``tool_manager`` cached_property.
            _ = self.tool_manager
            self._initialized = True

    def _agent_context_id(self) -> str | None:
        return self._db_agent_id or self.config.id

    def _bind_agent_context(self) -> None:
        set_agent_id(self._agent_context_id())
        set_agent_name(self.name)

    async def run(self, input: str, **kwargs: Any) -> AsyncGenerator[Event, None]:
        """Bind this agent's context for the full execution.

        Sub-agent subclasses wrap ``_do`` to add progress or custom behavior, so
        binding only inside ``Agent._do`` lets those wrappers inherit the parent
        dispatch task's agent context. Bind at ``run`` entry so child tools resolve
        the child agent's resources, then restore the caller's context afterward.
        """

        if not can_access_agent(type(self)._agent_definition.access, get_auth_principal()):
            raise PermissionError("Tenant admin permission required for this agent.")
        previous_agent_id = get_agent_id()
        previous_agent_name = get_agent_name()
        self._bind_agent_context()
        try:
            required_run_tools = run_tool_names(kwargs.get("request_context"))
            agent = (
                await self.with_runtime_tool_catalog()
                if required_run_tools or self._structured_output(kwargs.get("response_format"))
                else self
            )

            conversation_id = kwargs.get("conversation_id")
            call_id = kwargs.get("call_id")
            if conversation_id is not None and call_id is None:
                call_id = build_call_id("agent")
                kwargs["call_id"] = call_id
            async with standalone_writer.standalone_conversation_writer(
                conversation_id=conversation_id,
                call_id=call_id,
                parent_call_id=kwargs.get("parent_call_id"),
                user_id=kwargs.get("user_id"),
                message_id=kwargs.get("message_id"),
                agent_id=self._db_agent_id,
            ) as standalone_run:
                response_root = kwargs.get("root_call_id") or call_id

                # Each step of this generator may run in a different task, and therefore a
                # different Context (the tool executor drives a sub-agent's steps through
                # ``await_with_cancellation``). The response-root binding is set and reset
                # within one step and never held across a ``yield``.
                def bound_to_response_root() -> contextlib.AbstractContextManager[None]:
                    if conversation_id is None or response_root is None:
                        return contextlib.nullcontext()
                    return bind_response_root(response_root)

                terminal_events = []
                observed_outcome = []
                if conversation_id is not None:
                    with bound_to_response_root():  # the writer fence commits before the agent runs
                        async with tenant_write_scope(None) as session:
                            await response_write_fences.fence_generated_writer_in_session(
                                session,
                                conversation_id,
                                root_call_id=response_root,
                                call_id=call_id,
                                parent_call_id=kwargs.get("parent_call_id"),
                                required=True,
                            )
                events = super(Agent, agent).run(input=input, **kwargs)
                try:
                    while True:
                        with bound_to_response_root():
                            try:
                                event = await anext(events)
                            except StopAsyncIteration:
                                break
                        if standalone_run is not None:
                            if event.type in {EventType.ERROR, EventType.END}:
                                observed_outcome.append(event)
                            if event.type == EventType.END and event.call_id == call_id:
                                terminal_events.append(event)
                                continue
                        yield event
                finally:
                    with bound_to_response_root():
                        await events.aclose()
                if standalone_run is not None:
                    status, error_info = derive_run_status_from_events(observed_outcome, root_call_id=call_id)
                    with bound_to_response_root():
                        failure = await agent_chat_runtime.settle_conversation_run(
                            run_id=standalone_run.id, status=status, error_info=error_info
                        )
                    if failure is not None:
                        raise RuntimeError("Standalone conversation run could not finalize")
                    for event in terminal_events:
                        yield event
        except ApprovalDispatchParked as parked:
            if kwargs.get("parent_call_id") is not None:
                # Every accepted parent must unwind before the root relinquishes
                # its writer. A child cannot complete itself while it is parked.
                raise

            await foreground_approvals.park_foreground_approval(parked.job_id)
        finally:
            set_agent_id(previous_agent_id)
            set_agent_name(previous_agent_name)

    async def with_runtime_tool_catalog(self) -> "Agent":
        """Isolate the run's catalog and child roster while sharing definition services."""
        if not self._db_agent_id or self._run_tool_candidates is not None:
            return self

        agent = copy(self)
        agent.tool_manager = self.tool_manager.fork()
        agent._sub_agent_ids = self._sub_agent_ids.copy()
        catalog = await run_tool_catalog.load_run_tool_catalog()
        agent._run_tool_candidates = {
            name: row for name, row in catalog.items() if agent.tool_manager.get_tool(name) is None
        }
        agent._run_tool_fingerprints = {
            name: run_tool_fingerprint(row) for name, row in agent._run_tool_candidates.items()
        }
        for name, row in agent._run_tool_candidates.items():
            definition = present(tool_registry.get_tool(name), "run catalog tools are registered")
            agent.tool_manager.register_tool(definition.with_catalog_id(row.id))
            if (timeout := row.configuration.get("execution_timeout")) is not None:
                agent.tool_manager.set_execution_timeout_override(name, timeout)
        agent.tool_manager.apply_catalog_policies(
            self._db_agent_id,
            [
                SimpleNamespace(name=name, configuration=row.configuration)
                for name, row in agent._run_tool_candidates.items()
            ],
        )
        return agent

    def _register_tools(self, tools: list[Tool]) -> int:
        """Register tools into the agent's ToolManager; returns count of newly registered tools."""
        tools_registered = 0
        for tool in tools:
            if not self.tool_manager.has_tool_id(tool.id):
                self.tool_manager.register_tool(tool)
                tools_registered += 1
        return tools_registered

    @cached_property
    def tool_manager(self) -> ToolManager:
        """Get tool manager, creating if needed."""
        return ToolManager(agent_name=self.name)

    @cached_property
    def llm_service(self) -> LiteLLMService:
        """Use the injected transport or the process-wide service."""
        if self._llm_service is not None:
            return self._llm_service
        return get_llm_service()

    @cached_property
    def memory_manager(self) -> "ConversationMemoryManager":
        """Get conversation memory manager with cached configuration."""
        return ConversationMemoryManager(
            MemoryConfig.from_agent(self),
            llm_service=self.llm_service,
        )

    @property
    def identifier(self) -> str:
        """Get the unique identifier for this agent from the registry."""
        return f"agent_{self.name}"

    def register_tool(self, tool: "Tool") -> None:
        """
        Register a tool for this agent.
        """
        self._ensure_initialized()
        if not hasattr(tool, "name") or not tool.name:
            raise ValueError(f"Tool must have a name: {tool}")
        if not hasattr(tool, "id") or not tool.id:
            raise ValueError(f"Tool must have an ID: {tool}")

        if self.tool_manager.has_tool_id(tool.id):
            raise ValueError(
                f"Duplicate tool ID: Tool with ID '{tool.id}' is already registered for agent '{self.name}'."
            )
        self.tool_manager.register_tool(tool)

    def register_tools(self, tools: list["Tool"]) -> None:
        """Register multiple tools."""
        for tool in tools:
            self.register_tool(tool)

    def register_sub_agent(self, agent: "Agent") -> None:
        """Register a sub-agent directly in the tool manager.

        Sub-agents expose the same tool-protocol surface as ``Tool`` (``id``,
        ``name``, ``role``, ``get_tool_definition``, ``input_schema_openai``,
        ``run``) and are dispatched by ``ToolExecutor`` based on
        ``entry.role == ExecutionType.SUB_AGENT`` — no fake-Tool wrapper and
        no parallel ``sub_agents`` registry.
        """
        self._ensure_initialized()
        if not hasattr(agent, "name") or not agent.name:
            raise ValueError(f"Agent must have a name: {agent}")
        if agent.role != ExecutionType.SUB_AGENT:
            raise ValueError(
                f"register_sub_agent requires a SubAgent (role=SUB_AGENT); got '{agent.name}' with role={agent.role}"
            )
        if agent.name in self.tool_manager.tools:
            raise ValueError(f"Name '{agent.name}' is already registered on '{self.name}' (as a tool or sub-agent)")

        self.tool_manager.register_tool(agent)

    def register_sub_agents(self, agents: list[Any]) -> None:
        """Register multiple sub-agents."""
        for agent in agents:
            self.register_sub_agent(agent)

    @property
    def sub_agents(self) -> dict[str, "Agent"]:
        """Name-keyed view of registered sub-agents, projected from ``tool_manager``.

        There is no backing dict; this is the single source of truth for the
        sub-agent roster. Callers that need stable iteration or lookup should
        treat the returned dict as a snapshot (it is rebuilt on every access,
        which is cheap — N sub-agents per agent is small).
        """
        return {entry.name: cast("Agent", entry) for entry in self.tool_manager.iter_sub_agents()}

    def list_tools(self) -> list[str]:
        """List all registered tool names."""
        self._ensure_initialized()
        return self.tool_manager.list_tools(format="names")

    def list_sub_agents(self) -> list[str]:
        """List all registered sub-agent names."""
        return [entry.name for entry in self.tool_manager.iter_sub_agents()]

    def get_tools(self) -> list:
        """Return all registered tool objects."""
        self._ensure_initialized()
        return self.tool_manager.list_tools(format="objects")

    async def list_skills(self) -> list[Skill]:
        """Explicit skills and the skills this agent's tools, artifacts and goal include."""
        if not self._db_agent_id:
            return []
        return await list_runtime_skills(
            db=await get_database(),
            agent_id=self._db_agent_id,
            scope=get_skills(),
            tool_names=get_tools(),
            goal_mode_active=is_goal_mode_active(),
        )

    async def list_artifacts(self) -> list[Artifact]:
        """Explicit artifacts and outputs included by this agent’s resources."""
        if not self._db_agent_id:
            return []
        return [
            artifact
            for artifact in await list_runtime_artifacts(
                db=await get_database(), agent_id=self._db_agent_id, include_body=True
            )
            if runtime_resource_is_enabled(
                get_auth_principal(),
                resource_type="artifact_type",
                resource_name=artifact.name,
                resource_id=str(artifact.id),
            )
        ]

    async def bind_runtime_artifact_types(
        self,
        request_context: RuntimeContext,
        *,
        tool_names: frozenset[str] | None = None,
        omit_unavailable_producers: bool = True,
    ) -> frozenset[str]:
        """Bind this run's resource composition and return the artifact types the model may hand-author.

        The resource dependency graph is the single answer to which skills and
        artifact types this run has, and which producer tools are omitted because
        a resource they need is missing, paused, scope-excluded or
        policy-disabled. ``tool_names=None`` composes from the agent's assigned
        roots (callers that bind before the run's tool catalog is known); the
        main run rebinds with its exact callable tools, and with
        ``omit_unavailable_producers=False`` an explicitly selected producer
        whose resources are unavailable fails instead of being dropped.

        The returned subset is the stream parser's allow-list. Non-LLM-authored
        types are excluded from it: they are produced by their owning tool and
        must never be parsed out of model-authored prose, which would let the
        model fabricate their bodies.
        """

        if not self._db_agent_id:
            resources = RuntimeResourceCatalog(skills=[], artifacts=[])
        else:
            resources = await resource_composition.runtime_resource_catalog(
                db=await get_database(),
                agent_id=self._db_agent_id,
                skill_scope=request_context.skills,
                artifact_scope=request_context.artifacts,
                tool_names=tool_names,
                goal_mode_active=request_context.goal_mode_active,
                omit_unavailable_producers=omit_unavailable_producers,
            )
        set_runtime_resources(resources)
        return frozenset(
            artifact.name for artifact in resources.artifacts if is_llm_authored_artifact_type(artifact.name)
        )

    async def list_knowledge_bases(self) -> list[KnowledgeBaseCatalogEntry]:
        """KBs assigned to this agent via the agent_knowledge_bases junction."""
        if not self._db_agent_id:
            return []
        catalog = await list_knowledge_bases(db=await get_database(), agent_id=self._db_agent_id)
        return [
            knowledge_base
            for knowledge_base in catalog
            if runtime_principal_can_read_knowledge_base(
                get_auth_principal(), str(knowledge_base.id), knowledge_base.owner_scope
            )
            and runtime_resource_is_enabled(
                get_auth_principal(),
                resource_type="knowledge_base",
                resource_name=knowledge_base.name,
                resource_id=str(knowledge_base.id),
            )
        ]

    def register_sub_agent_id(self, agent_id: str) -> None:
        """
        Register a sub-agent ID for lazy loading (database-driven architecture).

        This method stores the agent ID without loading the full agent instance.
        The agent will be loaded on-demand when accessed via get_sub_agent().

        Args:
            agent_id: Database UUID of the sub-agent
        """
        if agent_id not in self._sub_agent_ids:
            self._sub_agent_ids.append(agent_id)

    async def get_sub_agent(self, agent_id: str) -> "Agent | None":
        """
        Lazy load a sub-agent by ID (database-driven architecture).

        This method loads the sub-agent from database on first access,
        then caches it for subsequent calls.

        Args:
            agent_id: Database UUID of the sub-agent

        Returns:
            Loaded agent instance or None if not found

        Raises:
            ImportError: If AgentFactory is not available
        """
        lookup = agent_id.strip()
        registered = self.tool_manager.get_tool_by_id(lookup) or self.tool_manager.get_tool(lookup)
        if registered is not None and registered.role == ExecutionType.SUB_AGENT:
            sub_agent = cast("Agent", registered)
            cache_key = str(getattr(sub_agent, "_db_agent_id", None) or lookup)
            if len(self._sub_agents_cache) >= 50 and cache_key not in self._sub_agents_cache:
                self._sub_agents_cache.popitem(last=False)
            self._sub_agents_cache[cache_key] = sub_agent
            if lookup != cache_key:
                self._sub_agents_cache[lookup] = sub_agent
            return sub_agent

        if lookup not in self._sub_agent_ids:
            return None

        lock = self._sub_agent_load_locks.get(lookup)
        if lock is None:
            lock = asyncio.Lock()
            self._sub_agent_load_locks[lookup] = lock

        # Don't pop the lock after use: a concurrent arrival could then create a
        # fresh lock and race create_from_db with a coroutine still inside the
        # critical section. The lock dict is bounded in practice by the number
        # of unique sub-agent IDs a tenant has — a small, stable set.
        async with lock:
            if lookup in self._sub_agents_cache:
                self._sub_agents_cache.move_to_end(lookup)
                return self._sub_agents_cache[lookup]

            try:
                sub_agent = await AgentFactory.create_from_db(lookup, llm_service=self._llm_service)
                if sub_agent:
                    if len(self._sub_agents_cache) >= 50:
                        self._sub_agents_cache.popitem(last=False)
                    self._sub_agents_cache[lookup] = sub_agent
                    return sub_agent
                return None

            except Exception as e:  # noqa: BLE001 — load failures are distinct from not-found
                runtime_events.log_sub_agent_failure(logger, lookup, redact_text(str(e), max_chars=500), exc_info=True)
                raise RuntimeError(f"Failed to load sub-agent {lookup}") from e

    def list_sub_agent_ids(self) -> list[str]:
        """
        List registered sub-agent IDs (database-driven architecture).

        Returns:
            List of sub-agent database UUIDs
        """
        return self._sub_agent_ids.copy()

    def _scoped_agent_state_key(self, context: ExecutionContext) -> str | None:
        """Metadata scope key for sub-agent checkpoints and scoped history state."""
        if not context.conversation_id or not context.parent_call_id:
            return None
        identity = self._db_agent_id or self.config.id or self.name
        # Scoped transcript rebuilds filter by sub-agent tool name, so include
        # the name to invalidate accelerators if an agent is renamed.
        return ConversationService.scoped_state_key(f"sub_agent:{identity}:{self.name}")

    @property
    def tool_definitions(self) -> list[dict[str, Any]]:
        """Get OpenAI-compatible tool definitions for registered tools."""
        return self.tool_manager.get_openai_tools()

    def _structured_output(self, response_format: dict[str, Any] | None) -> bool:
        """Whether the run answers with a response_format, which bypasses inline artifact tags."""
        return response_format is not None or self.config.llm_config.get("response_format") is not None

    def _resolve_selected_tool_definitions(
        self,
        selected_tools: list[str] | None,
        *,
        request_context: RuntimeContext | None = None,
    ):
        """
        Normalize and resolve tool definitions based on selected tool filters.
        """
        if selected_tools is not None:
            if not selected_tools:
                tools = []
            else:
                self._validate_selected_tool_filter_entries(selected_tools)
                tool_filter = list(selected_tools)
                selected_tool_names = set(self.tool_manager.get_filtered_tools(tool_filter=tool_filter, format="names"))

                graph: ResourceGraph = {
                    ("tool", name): {("tool", companion) for companion in companions}
                    for name, companions in TOOL_COMPANIONS.items()
                }
                required = resource_closure({("tool", name) for name in selected_tool_names}, graph)
                tool_filter.extend(name for _, name in sorted(required) if self.tool_manager.get_tool(name) is not None)
                tools = self.tool_manager.get_filtered_tool_definitions(tool_filter=tool_filter)
        else:
            tools = self.tool_definitions

        forked = self._run_tool_candidates is not None
        candidates = self._run_tool_candidates or {}
        required = run_tool_names(request_context)
        automatic = required.intersection(candidates)
        enforced = required if forked else automatic
        if forked and (missing := required - set(self.list_tools())):
            raise ValueError(f"Required run tools are missing or disabled: {', '.join(sorted(missing))}")
        if selected_tools is not None:
            selected_names = self._tool_names_from_definitions(tools)
            if missing := enforced - selected_names:
                raise ValueError(f"Run requires tools excluded by selected_tools: {', '.join(sorted(missing))}")
            if unavailable := selected_names.intersection(candidates) - automatic:
                raise ValueError(f"Tools are unavailable for this run: {', '.join(sorted(unavailable))}")
        elif candidates:
            tools = [
                definition
                for definition in tools
                if not self._tool_names_from_definitions([definition]).intersection(candidates)
            ]
            tools = (
                [*tools, *self.tool_manager.get_filtered_tool_definitions(tool_filter=sorted(automatic))]
                if automatic
                else tools
            )
        filtered = self._filter_tool_definitions_for_runtime(tools, request_context=request_context)
        if missing := enforced - self._tool_names_from_definitions(filtered):
            raise ValueError(f"Required run tools are unavailable: {', '.join(sorted(missing))}")
        return filtered

    def _validate_selected_tool_filter_entries(self, selected_tools: list[str] | None) -> None:
        validated_selected_tools = validate_selected_tools(selected_tools)
        if not validated_selected_tools:
            return
        unresolved = self.tool_manager.unresolved_tool_filter_entries(validated_selected_tools)
        if unresolved:
            raise ValueError(f"Unknown selected_tools entries for agent '{self.name}': {', '.join(unresolved)}")

    def _filter_tool_definitions_for_runtime(
        self,
        tools: list[dict[str, Any]],
        *,
        request_context: RuntimeContext | None,
    ) -> list[dict[str, Any]]:

        eval_environment = request_context.eval_environment if request_context is not None else None
        permitted = eval_environment_available_tools(eval_environment) if eval_environment is not None else None
        goal_mode_active = request_context is not None and request_context.goal_mode_active
        # A catalog read with no request context has no resolved memory consent, so memory is off, as for runs.
        memory_enabled = request_context is not None and request_context.memory_enabled
        automated_run = request_context is not None and request_context.automated
        chat_only = chat_only_tool_limit_applies()
        delegated = (
            request_context is not None and request_context.agent_invocation_mode is AgentInvocationMode.DELEGATED
        )
        non_interactive_child = delegated and request_context is not None and not request_context.interactive_client
        has_sub_agents = bool(self.list_sub_agents())
        background_task_id = request_context.background_task_id if request_context is not None else None

        resource_decisions = runtime_resource_decisions(get_auth_principal())
        runtime_resources = get_runtime_resources()
        unavailable_tool_names = (
            runtime_resources.unavailable_tool_names if runtime_resources is not None else frozenset()
        )
        if not memory_enabled:
            unavailable_tool_names |= MEMORY_TOOL_NAMES
        if request_context is None or not request_context.chat_search_enabled:
            unavailable_tool_names |= {"search_past_conversations"}

        has_mcp_tools = any(
            isinstance(self.tool_manager.get_tool(name), McpTool) for name in self._tool_names_from_definitions(tools)
        )
        filtered: list[dict[str, Any]] = []
        for definition in tools:
            function = definition.get("function") if isinstance(definition, dict) else None
            provider_name = function.get("name") if isinstance(function, dict) else None
            if not isinstance(provider_name, str) or not provider_name:
                filtered.append(definition)
                continue
            tool_name = self.tool_manager.resolve_tool_name(provider_name)
            if (
                request_context is not None
                and request_context.knowledge_bases == []
                and tool_name in KB_RETRIEVAL_TOOL_NAMES
            ):
                continue
            tool = self.tool_manager.get_tool(tool_name)
            if tool_name in MCP_RESOURCE_TOOL_NAMES and not has_mcp_tools:
                continue
            if (tool is None or tool.role not in (ExecutionType.AGENT, ExecutionType.SUB_AGENT)) and not (
                contributions.extension_contribution_registry.is_tool_runtime_enabled(tool_name)
            ):
                continue
            if eval_environment is not None and (
                tool is None or (permitted is not None and tool_name not in permitted)
            ):
                continue
            if (
                request_context is not None
                and isinstance(tool, Tool)
                and blocks_live_tool(request_context.tool_effects_mode, tool)
                and not tool._is_eval_environment_mock(eval_environment)
                and find_tool_mock(request_context.eval_tool_mocks, tool) is None
            ):
                continue
            if not executable_is_enabled_by_runtime_decisions(
                resource_decisions,
                executable=tool,
                resource_name=tool_name,
            ):
                continue
            if getattr(tool, "runtime_visibility", "always") == TOOL_RUNTIME_VISIBILITY_DIRECT_ONLY:
                continue
            if (
                not goal_mode_active
                and getattr(tool, "runtime_visibility", "always") == TOOL_RUNTIME_VISIBILITY_GOAL_MODE
            ):
                continue
            if automated_run and getattr(tool, "automated_runs", True) is False:
                continue
            if (
                chat_only
                and tool is not None
                and tool.role not in (ExecutionType.AGENT, ExecutionType.SUB_AGENT)
                and not chat_only_tool_is_allowed(tool_name, getattr(tool, "source", SYSTEM_TOOL_SOURCE))
            ):
                continue
            # Background sub-agent controls only act on tasks this agent's own
            # sub-agents run, so an agent without sub-agents can never use them.
            if getattr(tool, "requires_sub_agents", False) and not has_sub_agents:
                continue
            if tool_name in unavailable_tool_names:
                continue
            # Saved, selected and inherited question grants never transfer
            # ownership of the user conversation to a delegated worker.
            if delegated and tool_name == "ask_question":
                continue
            # Background-only tools (``message_parent``) act on this run's own
            # background job, so root and blocking runs are never offered them.
            if getattr(tool, "requires_background_run", False) and background_task_id is None:
                continue
            if non_interactive_child and getattr(tool, "show_prompt_to_user", False):
                continue
            filtered.append(definition)
        if len(filtered) == len(tools):
            return tools
        return filtered

    async def _resolve_user_visible_mcp_tool_names(
        self,
        tools: list[dict[str, Any]],
        *,
        user_id: str | None,
    ) -> set[str]:

        mcp_tools = []
        for runtime_name in self._tool_names_from_definitions(tools):
            runtime_tool = self.tool_manager.get_tool(runtime_name)
            if isinstance(runtime_tool, McpTool):
                mcp_tools.append(runtime_tool)
        return await McpService.resolve_user_visible_tool_names(mcp_tools, user_id=user_id)

    def _filter_mcp_tool_definitions_by_name(
        self,
        tools: list[dict[str, Any]],
        *,
        visible_mcp_tool_names: set[str],
    ) -> list[dict[str, Any]]:

        filtered: list[dict[str, Any]] = []
        changed = False
        for definition in tools:
            function = definition.get("function") if isinstance(definition, dict) else None
            provider_name = function.get("name") if isinstance(function, dict) else None
            runtime_name = (
                self.tool_manager.resolve_tool_name(provider_name) if isinstance(provider_name, str) else None
            )
            runtime_tool = self.tool_manager.get_tool(runtime_name) if runtime_name is not None else None
            if isinstance(runtime_tool, McpTool) and runtime_name not in visible_mcp_tool_names:
                changed = True
                continue
            filtered.append(definition)
        return filtered if changed else tools

    def _tool_names_from_definitions(self, tools: list[dict[str, Any]] | None) -> set[str]:
        names: set[str] = set()
        for definition in tools or []:
            function = definition.get("function") if isinstance(definition, dict) else None
            name = function.get("name") if isinstance(function, dict) else None
            if isinstance(name, str) and name:
                names.add(self.tool_manager.resolve_tool_name(name))
        return names

    def resolve_selected_tool_names(
        self,
        selected_tools: list[str] | None,
        *,
        request_context: RuntimeContext | None = None,
    ) -> set[str]:
        """Resolve selected tool names/IDs to registered runtime tool names.

        Without a ``request_context`` memory is off, so the memory tools are not included.
        """
        self._ensure_initialized()
        return self._tool_names_from_definitions(
            self._resolve_selected_tool_definitions(selected_tools, request_context=request_context)
        )

    def _tool_choice_for_llm_request(
        self,
        tool_choice: str | dict[str, Any] | None,
        tools: list[dict[str, Any]] | None,
    ) -> str | dict[str, Any]:
        """Return the provider-facing tool_choice for this LLM request."""
        if tool_choice in (None, "auto"):
            return "auto" if tools else "none"
        if tool_choice == "none":
            return "none"
        if tool_choice == "required":
            if not tools:
                raise ValueError("tool_choice='required' requires at least one enabled tool")
            return tool_choice
        if isinstance(tool_choice, dict):
            function = tool_choice.get("function")
            function_name = function.get("name") if isinstance(function, dict) else None
            if not isinstance(function_name, str) or not function_name:
                raise ValueError("tool_choice function choice requires a non-empty function.name")
            # ``function_name`` is non-None only when ``function`` is a dict, so
            # the guard above proves ``function`` is a dict here.
            function_choice = dict(function)  # pyright: ignore[reportCallIssue, reportArgumentType]
            provider_tool_names_by_runtime_name: dict[str, str] = {}
            for definition in tools or []:
                candidate_function = definition.get("function") if isinstance(definition, dict) else None
                provider_name = candidate_function.get("name") if isinstance(candidate_function, dict) else None
                if isinstance(provider_name, str) and provider_name:
                    provider_tool_names_by_runtime_name[self.tool_manager.resolve_tool_name(provider_name)] = (
                        provider_name
                    )
            available_tool_names = set(provider_tool_names_by_runtime_name)
            resolved_name = self.tool_manager.resolve_tool_name(function_name)
            if resolved_name not in available_tool_names:
                registered_tool = self.tool_manager.get_tool(function_name) or self.tool_manager.get_tool_by_id(
                    function_name
                )
                if registered_tool is not None:
                    resolved_name = registered_tool.name
            if resolved_name not in available_tool_names:
                raise ValueError(f"tool_choice references unknown tool for agent '{self.name}': {function_name}")
            return {
                **tool_choice,
                "function": {**function_choice, "name": provider_tool_names_by_runtime_name[resolved_name]},
            }
        raise ValueError("tool_choice must be 'auto', 'none', 'required', or a function choice object")

    async def _pending_conversation_inputs(
        self, context: ExecutionContext, excluded_part_ids: set[str]
    ) -> list[ConversationPartData]:
        """Read owned incoming messages for this conversation scope, regardless of sender."""
        if context.conversation_id is None:
            return []
        if context.parent_call_id is not None:
            parts = await ConversationService.get_pending_conversation_inputs(
                conversation_id=context.conversation_id,
                parent_call_id=context.call_id,
                exclude_part_ids=excluded_part_ids,
            )
            input_seqs = {message_seq(message) for message in context.conversation_history} | context.observed_part_seqs
            return [part for part in parts if part.seq not in input_seqs]
        user_id = get_user_id()
        if self._db_agent_id is None or user_id is None:
            return []
        return await pending_root_child_notices(
            conversation_id=context.conversation_id,
            agent_id=self._db_agent_id,
            user_id=user_id,
            excluded_part_ids=excluded_part_ids,
            input_history=context.conversation_history,
        )

    async def _has_pending_continuation_parts(
        self,
        *,
        context: ExecutionContext,
        run_state: _RunState,
        conversation_part_ids_appended_as_continuations: set[str],
    ) -> tuple[bool, Exception | None]:
        """Whether external input not yet appended as a continuation is pending.

        Mirrors the turn-top gates in ``_run_turn``. Used on the completion seam
        so input that arrived during the final turn is not stranded:

        - Root scope: a mid-turn deliverable user event (an ``artifact_action``
          or a non-blocking ``question_answered``) appended after the root
          user-message sequence.
        - Sub-agent scope: a non-blocking sub-agent with a scoped conversation
          can be a ``message_sub_agent`` target.

        Root event reads report errors through the trace phase. A background
        input read or intake-closure failure must fail the run rather than
        acknowledge messages that the run cannot safely consume.
        """
        if context.conversation_id is None or run_state.is_blocking_sub_agent:
            return False, None
        try:
            if context.parent_call_id is not None:
                claim = current_job_claim()
                if claim is not None and claim.job_id == sub_agent_async_job_id(
                    context.conversation_id, context.call_id
                ):
                    # Input admission takes this same lock. Close intake atomically with the last read,
                    # before teardown: later messages start another ordinary turn, even while the worker
                    # is still persisting diagnostics and its terminal result.
                    async with tenant_write_scope(None) as session:
                        await lock_processing_claim_in_session(session, claim)
                        if await self._pending_conversation_inputs(
                            context, conversation_part_ids_appended_as_continuations
                        ):
                            return True, None
                        await close_sub_agent_intake_in_session(session, claim.job_id)
                    await sub_agent_intake_closed(context)
                    return False, None
            if await self._pending_conversation_inputs(context, conversation_part_ids_appended_as_continuations):
                return True, None
            if context.parent_call_id is None and run_state.root_user_message_seq is not None:
                events = await ConversationService.get_root_deliverable_system_event_parts_after_seq(
                    conversation_id=context.conversation_id,
                    after_seq=run_state.root_user_message_seq,
                    trigger_types=ROOT_MID_TURN_DELIVERY_TRIGGER_TYPES,
                    exclude_part_ids=conversation_part_ids_appended_as_continuations,
                )
                return bool(events), None
            return False, None
        except (RootTurnAuthorityLost, RootTurnAuthorityUnavailable):
            raise
        except Exception as exc:  # noqa: BLE001 — expose a failed boundary read in its trace phase
            if context.parent_call_id is not None:
                raise
            logger.warning(
                "Completion-seam input recheck failed",
                event="agent.completion_continuation_recheck.failed",
                data={"conversation_id": context.conversation_id, "call_id": context.call_id, "error": str(exc)},
            )
            return False, exc

    def _run_model_turn_request(self, request: ModelTurnRequest) -> ModelTurnStream:
        """The built-in ``TurnSteps.model_turn``: one streamed model call."""
        return self._process_chat_turn(
            request.context,
            params=request.params,
            selected_tools=request.selected_tools,
            request_context=request.request_context,
            system_messages=request.system_messages,
            tools=request.tools,
            injection_invariants=request.injection_invariants,
            allowed_artifact_types=request.allowed_artifact_types,
            resolved_tenant_model=request.resolved_tenant_model,
            durable_stream=request.durable_stream,
            context_usage_snapshot_tasks=request.context_usage_snapshot_tasks,
        )

    async def _process_chat_turn(
        self,
        context: ExecutionContext,
        *,
        params: LLMCallOverrides | None = None,
        selected_tools: list[str] | None = None,
        request_context: RuntimeContext | None = None,
        system_messages: list[dict[str, Any]] | None = None,
        tools: list[dict[str, Any]] | None = None,
        injection_invariants: RuntimeContextInvariants | None = None,
        allowed_artifact_types: frozenset[str] = frozenset(),
        resolved_tenant_model: ResolvedTenantModel | None = None,
        durable_stream: bool = True,
        context_usage_snapshot_tasks: list[asyncio.Task[Any]] | None = None,
    ) -> AsyncGenerator[tuple[Event | None, ChatTurnResult | None], None]:
        """Run one LLM chat turn and yield (event, None) for streaming deltas.

        The final yield is (None, ChatTurnResult) containing the accumulated
        buffers.  Callers should forward non-None events to the outer stream
        and consume the ChatTurnResult to decide what to do next.
        """
        turn = _ChatTurn(
            agent=self,
            context=context,
            params=params,
            selected_tools=selected_tools,
            request_context=request_context,
            system_messages=system_messages,
            tools=tools,
            injection_invariants=injection_invariants,
            allowed_artifact_types=allowed_artifact_types,
            resolved_tenant_model=resolved_tenant_model,
            durable_stream=durable_stream,
            context_usage_snapshot_tasks=context_usage_snapshot_tasks,
        )
        turn.initialize()

        try:
            async with contextlib.aclosing(turn.consume_chat()) as events:
                async for item in events:
                    yield item
            turn.validate_payload()
            # Force a final checkpoint so trailing chars below the coalescing
            # thresholds (`DURABLE_TEXT_CHECKPOINT_MIN_CHARS` / `..._SECONDS`)
            # land in the durable row before the next stage runs. The gap
            # between "stream finished cleanly" and
            # `_persist_final_assistant_turn` (which can be many awaits later
            # in the chat-turn loop) is wide enough that a cancellation or
            # process crash would drop those last chars from durable storage
            # even though the in-memory `content_buffer` is correct.
            await turn.finalize_durable_text()
        finally:
            # Model exhaustion leaves the segment open through the last streaming flush.
            # Finish recording a stop even if the cancellation signal arrives during cleanup.
            exc = sys.exc_info()[1]
            terminal = (
                None
                if exc is None or turn.durable_finalized
                else early_exit_terminal_state(
                    exc,
                    segment_open=bool(turn.durable_text_part_id),
                    error_fields=_exception_error_fields,
                )
            )
            if terminal is not None:
                flush = turn._checkpoint_durable_text(*terminal, force=True, raise_on_failure=False)
                if terminal[0] == "cancelled_partial":
                    with recording_own_cancellation():
                        await await_cancellation_safe(flush)
                else:
                    await flush

        # Complete this provider round before another request can admit sources.
        async with contextlib.aclosing(turn.finish_content()) as events:
            async for item in events:
                yield item

        for phase_event in completed_phase_events(
            context,
            name="reasoning_output",
            label="Reasoning output",
            started_at=turn.reasoning_started_at,
            ended_at=turn.reasoning_completed_at,
            start_seq=turn.reasoning_segment_start_seq,
            result={"characters": len(turn.turn_reasoning or turn.reasoning_buffer)},
            parent_call_id=turn.reasoning_enclosing_phase.call_id,
        ):
            _dispatch_trace_phase_completion(context, phase_event)
            yield phase_event, None

        for phase_event in completed_phase_events(
            context,
            name="text_output",
            label="Text output",
            started_at=turn.content_started_at,
            ended_at=turn.content_completed_at,
            start_seq=turn.content_segment_start_seq,
            result={"characters": len(turn.content_buffer)},
            # Mark this turn's text terminus so ``Executable.run`` closes the
            # current result-text segment and joins the next turn's answer with a
            # blank line instead of fusing it into this turn's trailing narration.
            # The marker names the executable that owns the segment, because the
            # phase itself nests under the model stream rather than the call.
            end_additional_data={RESULT_SEGMENT_BOUNDARY_KEY: context.call_id},
            parent_call_id=turn.content_enclosing_phase.call_id,
        ):
            _dispatch_trace_phase_completion(context, phase_event)
            yield phase_event, None

        yield (
            None,
            ChatTurnResult(
                content="" if turn.turn_generation_feedback else turn.content_buffer,
                tool_calls=turn.tool_calls,
                reasoning=turn.turn_reasoning,
                content_start_seq=turn.content_segment_start_seq,
                reasoning_start_seq=turn.reasoning_segment_start_seq,
                finish_reason=turn.turn_finish_reason,
                content_started_at=turn.content_started_at,
                content_completed_at=turn.content_completed_at,
                reasoning_started_at=turn.reasoning_started_at,
                reasoning_completed_at=turn.reasoning_completed_at,
                durable_text_part_id=turn.durable_text_part_id,
                citation_invocation=turn.turn_citations,
                thinking_blocks=turn.turn_thinking_blocks,
                reasoning_items=turn.turn_reasoning_items,
                reasoning_provenance=turn.turn_reasoning_provenance,
                streamed_artifact_ids=turn.turn_streamed_artifact_ids,
                artifact_publications=turn.turn_artifact_publications,
                stream_diagnostics=turn.turn_stream_diagnostics,
                generation_feedback=turn.turn_generation_feedback,
                turn_completion_phase=turn.turn_completion_phase,
            ),
        )

    def to_dict(self) -> dict[str, Any]:
        """Convert agent to dictionary."""
        return {
            **super().to_dict(),
            "sub_agent_count": len(self.list_sub_agents()),
            "knowledge_base_count": len(self._registered_knowledge_bases),
            "icon_color": self.config.icon_color,
            "llm_config": self.config.llm_config,
            "memory_policy": self.config.memory_policy.model_dump(),
            "kb_retrieval_options": self.config.kb_retrieval_options.model_dump(),
        }


@dataclasses.dataclass(eq=False, repr=False)
class _ChatTurn:
    """Accumulate one chat turn and checkpoint visible content as it arrives."""

    agent: "Agent"
    context: ExecutionContext
    params: LLMCallOverrides | None
    selected_tools: list[str] | None
    request_context: RuntimeContext | None
    system_messages: list[dict[str, Any]] | None
    tools: list[dict[str, Any]] | None
    injection_invariants: RuntimeContextInvariants | None
    allowed_artifact_types: frozenset[str]
    resolved_tenant_model: ResolvedTenantModel | None
    durable_stream: bool
    context_usage_snapshot_tasks: list[asyncio.Task[Any]] | None

    def initialize(self) -> None:
        self.content_buffer = ""
        self.content_segment_start_seq: int = 0
        self.reasoning_segment_start_seq: int | None = None
        self.content_started_at: datetime | None = None
        self.content_completed_at: datetime | None = None
        self.reasoning_started_at: datetime | None = None
        self.reasoning_completed_at: datetime | None = None
        # ``text_output`` / ``reasoning_output`` are synthesized below, after the
        # stream has closed, from timestamps recorded while the deltas arrived.
        # These track which phase was actually open at each of those moments so
        # the synthesized phases nest under the work that contained them (the
        # model stream) instead of hanging flat off the agent call.
        self.content_enclosing_phase = EnclosingTracePhase()
        self.reasoning_enclosing_phase = EnclosingTracePhase()
        self.tool_calls: list[dict[str, Any]] = []
        self.turn_reasoning = ""
        self.turn_finish_reason: str | None = None
        # Buffer for reasoning chunks streamed as ``content_type=="reasoning"``
        # events. Used as the fallback for ``turn_reasoning`` when the final
        # dict event omits ``reasoning_summary`` (some providers don't emit
        # it) — without this, streamed reasoning would be persisted as empty.
        self.reasoning_buffer = ""
        self.turn_thinking_blocks: list[dict[str, Any]] | None = None
        self.turn_reasoning_items: dict[str, Any] | None = None
        self.turn_reasoning_provenance: dict[str, Any] | None = None
        self.turn_streamed_artifact_ids: list[str] = []
        self.turn_artifact_publications: tuple[ArtifactData, ...] = ()
        self.turn_stream_diagnostics: dict[str, Any] | None = None
        self.turn_generation_feedback: str | None = None
        self.turn_rejected_output: str | None = None
        self.turn_completion_phase: TracePhase | None = None
        self.durable_text_part_id: str | None = None
        self.durable_finalized = False
        self.saw_terminal_payload = False
        self.last_durable_checkpoint_at = 0.0
        self.last_durable_checkpoint_len = 0
        self.durable_write_task: asyncio.Task[Any] | None = None
        self.preserved_artifact_markers = ""
        self.context.citation_invocation = None
        self.turn_citations: CitationInvocation | None = None
        self.citation_stream_events: dict[str, Event] = {}
        self.outward_content_length = 0

    async def consume_chat(self) -> AsyncGenerator[tuple[Event | None, ChatTurnResult | None], None]:
        decision = self.context.reply_decision
        reply = ReplyStream(decision) if decision and decision.optional else None
        async with contextlib.aclosing(
            self.agent.chat(
                messages=self.context.conversation_history,
                context=self.context,
                params=self.params,
                selected_tools=self.selected_tools,
                request_context=self.request_context,
                system_messages=self.system_messages,
                tools=self.tools,
                injection_invariants=self.injection_invariants,
                allowed_artifact_types=self.allowed_artifact_types,
                resolved_tenant_model=self.resolved_tenant_model,
                context_usage_snapshot_tasks=self.context_usage_snapshot_tasks,
                defer_artifact_publication=not self.durable_stream,
            )
        ) as owned_stream:
            async for event, payload in owned_stream:
                if payload is not None:
                    if self.turn_citations is None:
                        self.turn_citations = self.context.citation_invocation
                    self.saw_terminal_payload = True
                    self.turn_completion_phase = payload.turn_completion_phase
                    final_response = reply.finish(payload, self.content_buffer) if reply else payload.final_response
                    if final_response:
                        if not self.content_buffer:
                            synthetic_seq = self.context.next_seq()
                            self.content_buffer = final_response
                            self.content_segment_start_seq = synthetic_seq
                            self.content_started_at = utc_now_aware()
                            self.content_completed_at = self.content_started_at
                            await self._checkpoint_durable_text()
                            yield (
                                self._outward_delta(
                                    Event.delta(
                                        call_id=self.context.call_id,
                                        content=final_response,
                                        parent_call_id=self.context.parent_call_id,
                                        root_call_id=self.context.root_call_id,
                                        metadata=self.context.metadata,
                                        seq=synthetic_seq,
                                    ),
                                    "text",
                                ),
                                None,
                            )
                        elif final_response.startswith(self.content_buffer):
                            missing_suffix = final_response[len(self.content_buffer) :]
                            if missing_suffix:
                                synthetic_seq = self.context.next_seq()
                                self.content_buffer = final_response
                                self.content_completed_at = utc_now_aware()
                                self.content_enclosing_phase.sample()
                                await self._checkpoint_durable_text()
                                yield (
                                    self._outward_delta(
                                        Event.delta(
                                            call_id=self.context.call_id,
                                            content=missing_suffix,
                                            parent_call_id=self.context.parent_call_id,
                                            root_call_id=self.context.root_call_id,
                                            metadata=self.context.metadata,
                                            seq=synthetic_seq,
                                        ),
                                        "text",
                                    ),
                                    None,
                                )
                        else:
                            runtime_events.log_agent_response_stream_diverged(
                                logger, len(self.content_buffer), len(final_response)
                            )
                    self.tool_calls = payload.tool_calls
                    self.turn_reasoning = payload.reasoning_summary or self.reasoning_buffer
                    self.turn_thinking_blocks = payload.thinking_blocks
                    self.turn_reasoning_items = payload.reasoning_items
                    self.turn_reasoning_provenance = payload.reasoning_provenance
                    self.turn_finish_reason = payload.finish_reason
                    self.turn_streamed_artifact_ids = list(payload.streamed_artifact_ids)
                    self.turn_artifact_publications = payload.artifact_publications
                    self.turn_stream_diagnostics = payload.stream_diagnostics
                    self.turn_generation_feedback = payload.generation_feedback
                    self.turn_rejected_output = payload.rejected_output
                    break
                if event is None:
                    raise LLMProtocolError("Chat stream item must include an event or terminal payload")
                if type(event.seq) is int and self.context.seq_counter <= event.seq:
                    self.context.seq_counter = event.seq + 1
                _dispatch_trace_phase_completion(self.context, event)
                self.content_enclosing_phase.observe(event)
                self.reasoning_enclosing_phase.observe(event)
                if event.type == EventType.DELTA:
                    if isinstance(event.content, str):
                        if self.turn_citations is None:
                            self.turn_citations = self.context.citation_invocation
                        if is_reasoning_content_type(getattr(event.metadata, "content_type", None)):
                            if self.reasoning_segment_start_seq is None:
                                self.reasoning_segment_start_seq = (
                                    event.seq if type(event.seq) is int else self.context.next_seq()
                                )
                                self.reasoning_started_at = event.timestamp
                            self.reasoning_completed_at = event.timestamp
                            self.reasoning_buffer += event.content
                            self.reasoning_enclosing_phase.sample()
                            yield self._outward_delta(event, "reasoning"), None
                            continue
                        if reply is not None:
                            event = dataclasses.replace(event, content=reply.feed(event.content))
                            if not event.content:
                                continue
                        if not self.content_buffer:
                            self.content_segment_start_seq = (
                                event.seq if type(event.seq) is int else self.context.next_seq()
                            )
                            self.content_started_at = event.timestamp
                        self.content_buffer += event.content
                        self.content_completed_at = event.timestamp
                        self.content_enclosing_phase.sample()
                        await self._checkpoint_durable_text()
                        yield self._outward_delta(event, "text"), None
                    elif isinstance(event.content, dict) and get_live_stream_content_type(event.content):
                        yield event, None
                elif event.type == EventType.ERROR:
                    error_message = (event.content or {}).get("error_message", "Unknown error")
                    error_type = (event.content or {}).get("error_type", "ChatError")
                    await self._checkpoint_durable_text(
                        "failed_partial",
                        {"error_message": error_message, "error_type": error_type},
                        force=True,
                        raise_on_failure=False,
                    )
                    raise AgentStreamEventError(str(error_type), str(error_message))
                else:
                    yield event, None

    def validate_payload(self) -> None:
        if not self.saw_terminal_payload:
            # The chat() protocol guarantees a single terminal
            # ``(None, ChatTurnPayload)`` yield carrying the turn's
            # accumulated state. Exhausting without it means a contract
            # violation (e.g. a SubAgent override that forgot the terminal
            # tuple) — fail loudly instead of silently persisting an empty
            # turn with default tool_calls/reasoning.
            raise RuntimeError("chat() generator exhausted without yielding a terminal ChatTurnPayload")
        if self.turn_generation_feedback:
            # Buffered artifacts such as HTML canvas have no live result
            # snapshot. Retain their trusted presentation markers as well
            # as their stored objects; otherwise a text discard hides them.
            committed_ids = set(self.turn_streamed_artifact_ids)
            self.preserved_artifact_markers = "\n".join(
                {
                    match.group("artifact_id"): match.group(0)
                    for match in ARTIFACT_MARKER_TAG_PATTERN.finditer(self.content_buffer)
                    if match.group("artifact_id") in committed_ids
                    and match.group("stream_status") == "complete"
                    and match.group("renderable") == "true"
                }.values()
            )

    async def finalize_durable_text(self) -> None:
        if self.durable_text_part_id and not self.durable_finalized:
            if self.turn_generation_feedback and self.preserved_artifact_markers:
                # Finalize only server-authored markers in the existing row;
                # no rejected prose survives and no per-artifact I/O is added.
                rejected_content = self.content_buffer
                self.content_buffer = self.preserved_artifact_markers
                try:
                    await self._checkpoint_durable_text("completed", force=True)
                finally:
                    self.content_buffer = rejected_content
            elif self.turn_generation_feedback:
                await self._checkpoint_durable_text(
                    "failed_partial",
                    {
                        "error_type": "GeneratedContentValidationError",
                        "error_message": GENERATED_CONTENT_FAILURE_USER_MESSAGE,
                    },
                    force=True,
                )
                # Retire prose, not already committed artifacts. This shared
                # seam also covers the forced-final turn.
                await ExecutionService.supersede_assistant_message_state(self.durable_text_part_id)
                if self.context.assistant_message_state_part_id == self.durable_text_part_id:
                    self.context.assistant_message_state_part_id = None
                    self.context.assistant_message_state = None
                self.durable_text_part_id = None
            else:
                await self._checkpoint_durable_text(force=True)

    async def finish_content(self) -> AsyncGenerator[tuple[Event | None, ChatTurnResult | None], None]:
        if self.turn_citations is not None:
            for channel, source_event in self.citation_stream_events.items():
                tail = self.turn_citations.finish(channel)
                if tail:
                    if channel == "text":
                        self.outward_content_length += len(tail)
                    yield dataclasses.replace(source_event, content=tail, seq=self.context.next_seq()), None

        if self.turn_generation_feedback and self.content_buffer:
            # Public control frame: trace phases can be omitted from SSE. The
            # range/count lets clients retract even coalesced text deltas while
            # retaining earlier turns, reasoning and committed live artifacts.
            yield (
                self.agent._turn_status_event(
                    self.context,
                    {
                        "status": "repairing_generated_content",
                        RESULT_SEGMENT_DISCARD_KEY: self.context.call_id,
                        "result_segment_start_seq": self.content_segment_start_seq,
                        "result_segment_characters": self.outward_content_length,
                    },
                ),
                None,
            )
            if self.preserved_artifact_markers:
                yield (
                    Event.delta(
                        call_id=self.context.call_id,
                        parent_call_id=self.context.parent_call_id,
                        root_call_id=self.context.root_call_id,
                        content=self.preserved_artifact_markers,
                        metadata=self.context.metadata,
                        seq=self.context.next_seq(),
                    ),
                    None,
                )

        # A rejected artifact is quoted to the one model call that answers its validation
        # result. A call that produced nothing answered nothing, so its retry sees the quote again.
        if self.content_buffer or self.tool_calls or self.turn_generation_feedback:
            for earlier_message in self.context.conversation_history:
                earlier_message.pop(PENDING_ARTIFACT_CORRECTION_KEY, None)
        if self.turn_generation_feedback:
            # The validation result is an ordinary conversation message, stored as a system
            # event and appended here in the shape history replay rebuilds from that row.
            # Only facts are stored; the rejected artifact itself rides on the live message
            # and is never written.
            kept_artifacts = [
                f"{match.group('artifact_type')} ({match.group('artifact_id')})"
                for match in ARTIFACT_MARKER_TAG_PATTERN.finditer(self.preserved_artifact_markers)
            ]
            if kept_artifacts:
                self.turn_generation_feedback += "\nAlready saved and visible: " + ", ".join(kept_artifacts) + "."
            validation_event = build_system_event(
                kind=SystemEventKind.ARTIFACT_VALIDATION,
                trigger_display="Artifact validation failed",
                body=self.turn_generation_feedback,
            )
            validation_message: dict[str, Any] = {
                "role": MessageRole.USER,
                "content": validation_event.content,
                INJECTED_CONTINUATION_KEY: True,
                PENDING_ARTIFACT_CORRECTION_KEY: self.turn_rejected_output or "",
            }
            if self.context.conversation_id:
                validation_part = await persist_built_system_event(
                    conversation_id=self.context.conversation_id,
                    part_id=_segment_part_id(self.context, "artifact_validation", self.context.next_seq()),
                    event=validation_event,
                    parent_call_id=self.context.call_id if self.context.parent_call_id else None,
                    root_call_id=self.context.root_call_id,
                )
                stamp_user_message(validation_message, validation_part.started_at, is_event=True)
                validation_message[SEQ_KEY] = validation_part.seq
                # The event row takes the next conversation seq; this run's later rows follow it.
                await adopt_owned_seq_block(self.context)
            self.context.conversation_history.append(validation_message)

    def _citation_metadata(self) -> dict[str, Any]:
        if self.turn_citations is None:
            return {}
        return {CITATION_AUTHORITY_METADATA_KEY: self.turn_citations.authority.to_metadata()}

    def _outward_delta(self, event: Event, channel: str) -> Event:
        if self.turn_citations is None:
            self.turn_citations = self.context.citation_invocation
        if self.turn_citations is None and self.context.conversation_id is not None:
            # Custom chat producers without admitted input cannot resolve
            # guessed refs, even when their conversation is accessible.
            self.turn_citations = CitationInvocation(
                CitationAuthority(self.context.conversation_id, self.context.call_id, (), ()),
                {},
                surface="unadmitted_stream",
            )
        rendered = present(event.content, "every caller passes a text delta")
        if self.turn_citations is not None and not (
            channel == "text" and self.params is not None and self.params.response_format
        ):
            self.citation_stream_events[channel] = event
            rendered = self.turn_citations.feed(channel, rendered)
        if channel == "text":
            self.outward_content_length += len(rendered)
        return dataclasses.replace(event, content=rendered)

    async def _run_durable_write(self, coro: Awaitable[Any], stream_state: str) -> None:
        try:
            await coro
        except Exception as exc:  # noqa: BLE001 — record durable write failures before caller propagation
            _record_context_error(self.context, f"Agent.checkpoint assistant message ({stream_state})", exc)
            raise

    async def _await_durable_write_task(self) -> None:
        if self.durable_write_task is None:
            return
        task = self.durable_write_task
        self.durable_write_task = None
        await task

    async def _begin_assistant_message_state_durable(
        self,
        part_id: str,
        *,
        content: str,
        started_at: datetime | None,
    ) -> None:
        # Mirror ``ExecutionService.begin_assistant_message_state`` but route
        # the INSERT through the outbox so a hard kill before the apply still
        # recovers the row. ``enqueue_outbox_and_apply`` commits the durable
        # outbox row, then AWAITS the apply so the assistant row is present
        # before the subsequent (possibly terminal) checkpoint UPDATEs it —
        # without that ordering a coalesced terminal checkpoint would find no
        # row and lose the full buffered content + failure metadata. The
        # streaming metadata/status match ``begin_assistant_message_state``.
        outbox_started_at = time.perf_counter()
        try:
            await enqueue_outbox_and_apply(
                HANDLER_RECORD_AGENT_TEXT_SEGMENT,
                {
                    "conversation_id": self.context.conversation_id,
                    "call_id": self.context.call_id,
                    "parent_call_id": None,
                    "root_call_id": self.context.root_call_id,
                    "content": content,
                    "seq": self.content_segment_start_seq,
                    "part_id": part_id,
                    "status": "streaming",
                    "extra_metadata": {
                        **self._citation_metadata(),
                        "content_type": "text",
                        "stream_state": "streaming",
                        "partial": True,
                    },
                    "started_at": iso_or_none(started_at),
                },
            )
        finally:
            record_outbox_enqueue_duration_metric(
                self.context,
                handler_name=HANDLER_RECORD_AGENT_TEXT_SEGMENT,
                started_at=outbox_started_at,
            )

    async def _checkpoint_durable_text(
        self,
        stream_state: str = "streaming",
        error_info: dict[str, Any] | None = None,
        *,
        force: bool = False,
        raise_on_failure: bool = True,
    ) -> None:
        if not self.durable_stream or not self.context.conversation_id or self.context.parent_call_id is not None:
            return
        if not self.content_buffer:
            return
        try:
            created = False
            checkpoint_at = time.monotonic()
            terminal_checkpoint = stream_state != "streaming" or force
            if self.durable_text_part_id is None:
                new_part_id = _segment_part_id(self.context, "stream_text", self.content_segment_start_seq)
                self.durable_text_part_id = new_part_id
                self.context.assistant_message_state_part_id = self.durable_text_part_id
                self.context.assistant_message_state = "streaming"
                if terminal_checkpoint:
                    begin_coro = ExecutionService.begin_assistant_message_state(
                        conversation_id=self.context.conversation_id,
                        call_id=self.context.call_id,
                        parent_call_id=None,
                        root_call_id=self.context.root_call_id,
                        seq=self.content_segment_start_seq,
                        part_id=new_part_id,
                        content=self.content_buffer,
                        started_at=self.content_started_at,
                        stream_state=stream_state,
                        extra_metadata=self._citation_metadata(),
                    )
                    await self._run_durable_write(begin_coro, "streaming")
                else:
                    # Route the first begin INSERT through the outbox so the
                    # durable row survives a hard kill: ``enqueue_outbox``
                    # commits the intent synchronously, then applies inline.
                    # ``part_id`` is the idempotency key, so a later
                    # completion checkpoint that re-enqueues under the same id
                    # (when the inline-apply has not landed yet) collides on
                    # the PK and is absorbed — exactly one row. Trailing
                    # deltas between checkpoints are not outboxed and are
                    # acceptable to lose on a crash.
                    self.durable_write_task = fire_and_forget(
                        self._run_durable_write(
                            self._begin_assistant_message_state_durable(
                                new_part_id,
                                content=self.content_buffer,
                                started_at=self.content_started_at,
                            ),
                            "streaming",
                        ),
                        description="assistant message streaming begin",
                    )
                created = True
                self.last_durable_checkpoint_at = checkpoint_at
                self.last_durable_checkpoint_len = len(self.content_buffer)

            should_checkpoint = terminal_checkpoint
            if not should_checkpoint and not created:
                chars_since_checkpoint = len(self.content_buffer) - self.last_durable_checkpoint_len
                seconds_since_checkpoint = checkpoint_at - self.last_durable_checkpoint_at
                should_checkpoint = (
                    chars_since_checkpoint >= DURABLE_TEXT_CHECKPOINT_MIN_CHARS
                    or seconds_since_checkpoint >= DURABLE_TEXT_CHECKPOINT_MIN_INTERVAL_SECONDS
                )

            if should_checkpoint:
                if terminal_checkpoint and self.durable_write_task is not None:
                    # Finish the first INSERT before a stop can issue its cancellation UPDATE.
                    await await_cancellation_safe(self._await_durable_write_task())
                elif not terminal_checkpoint and self.durable_write_task is not None:
                    if not self.durable_write_task.done():
                        return
                    await self._await_durable_write_task()
                checkpoint_coro = ExecutionService.checkpoint_assistant_message_state(
                    part_id=self.durable_text_part_id,
                    content=self.content_buffer,
                    stream_state=stream_state,
                    error_info=error_info,
                    completed_at=self.content_completed_at,
                )
                if terminal_checkpoint:
                    await self._run_durable_write(checkpoint_coro, stream_state)
                else:
                    self.durable_write_task = fire_and_forget(
                        self._run_durable_write(checkpoint_coro, stream_state),
                        description="assistant message streaming checkpoint",
                        on_error=lambda _exc: None,
                    )
                self.last_durable_checkpoint_at = checkpoint_at
                self.last_durable_checkpoint_len = len(self.content_buffer)
            self.context.assistant_message_state_part_id = self.durable_text_part_id
            self.context.assistant_message_state = stream_state
            self.durable_finalized = stream_state != "streaming"
        except Exception:  # noqa: BLE001 — streaming checkpoints stay best-effort until the terminal flush
            if terminal_checkpoint and raise_on_failure:
                raise
