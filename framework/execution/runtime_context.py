"""Typed per-run agent runtime context."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from dataclasses import dataclass, field, fields
from datetime import date, datetime
from enum import StrEnum
from typing import TYPE_CHECKING, Any, Literal

from framework.context.message_roles import SYSTEM_CACHE_BREAKPOINT_OFFSET_KEY, MessageRole
from framework.database.base import PromptBlockDefinition
from framework.evals.tool_behavior import EvaluationToolMock
from framework.execution.mcp_runtime_cache import CacheKey, McpRuntimeCache
from framework.execution_contract import ToolOperation
from framework.goals.outbound_actions import GoalAutonomy, validate_goal_autonomy
from framework.memory_policy import MemoryPolicy
from framework.models.approval_models import ToolApprovalEvidence
from framework.models.skill_preview import SkillPreviewDefinition
from framework.models.system_prompt_provenance import SystemPromptProvenance, prompt_sha256
from framework.plugins.budget_context import BudgetContext
from framework.plugins.knowledge_scope import KnowledgeBaseScopeProjection
from framework.utils.retrieval_mode import RetrievalMode, validate_retrieval_mode
from framework.utils.validation import is_unpadded_str
from framework.vision.slide_context import AutomaticSlideContext

if TYPE_CHECKING:
    from framework.connections.runtime import ToolConnections
    from framework.execution.oauth_continuation import _OAuthContinuationAuthority


class AgentInvocationMode(StrEnum):
    """The caller-owned execution position that determines prompt guidance."""

    DIRECT = "direct"
    DELEGATED = "delegated"


@dataclass(frozen=True)
class StoredSystemPrompt:
    """The system message an agent scope of a conversation stored on its first request."""

    content: str
    cache_breakpoint_offsets: tuple[int, ...]
    # Names of the runtime prompt blocks rendered into ``content``.
    block_names: tuple[str, ...]
    provenance: SystemPromptProvenance | None = None
    scope_key: str | None = field(default=None, compare=False)

    def __post_init__(self) -> None:
        if not isinstance(self.content, str):
            raise ValueError("A stored system prompt must have string content")
        if self.provenance is not None and self.provenance.sha256 != prompt_sha256(self.content):
            raise ValueError("Stored system prompt provenance does not match its content")
        offsets = tuple(self.cache_breakpoint_offsets)
        if any(type(offset) is not int or not 0 < offset < len(self.content) for offset in offsets):
            raise ValueError("A stored system prompt's cache breakpoint offsets must lie inside its content")
        object.__setattr__(self, "cache_breakpoint_offsets", offsets)
        object.__setattr__(
            self, "block_names", tuple(_exact_string_list_or_empty(list(self.block_names), "block_names"))
        )

    @classmethod
    def from_system_message(
        cls, message: Mapping[str, Any], *, block_names: list[str], provenance: SystemPromptProvenance | None = None
    ) -> StoredSystemPrompt:
        offsets = message.get(SYSTEM_CACHE_BREAKPOINT_OFFSET_KEY)
        return cls(
            content=message["content"],
            cache_breakpoint_offsets=() if offsets is None else (offsets,) if isinstance(offsets, int) else offsets,
            block_names=tuple(block_names),
            provenance=provenance,
        )

    def system_message(self) -> dict[str, Any]:
        message: dict[str, Any] = {"role": MessageRole.SYSTEM, "content": self.content}
        if self.cache_breakpoint_offsets:
            offsets = self.cache_breakpoint_offsets
            message[SYSTEM_CACHE_BREAKPOINT_OFFSET_KEY] = offsets[0] if len(offsets) == 1 else offsets
        return message


# Fields of removed capabilities that async jobs queued before the removal may still carry; they are discarded so
# those jobs stay runnable.
RETIRED_RUNTIME_CONTEXT_FIELDS = frozenset({"approval_response_channel", "browser_location", "stored_system_prompt"})


@dataclass
class RuntimeContext:
    """Per-run context shared by prompt assembly, tools, and sub-agents."""

    oauth_continuation_authority: _OAuthContinuationAuthority | None = field(default=None, repr=False, compare=False)
    user_company: str | None = None
    mcp_runtime_cache: McpRuntimeCache = field(default_factory=McpRuntimeCache, repr=False, compare=False)
    user_timezone: str | None = None
    user_name: str | None = None
    user_email: str | None = None
    user_title: str | None = None
    user_department: str | None = None
    user_is_manager: bool = False
    personalization: dict[str, str] | None = None
    system_prompt_override: str | None = None
    agent_invocation_mode: AgentInvocationMode | None = None
    runtime_prompt_blocks: dict[str, str] = field(default_factory=dict)
    prompt_configs: dict[str, Any] = field(default_factory=dict)
    # The run's resolved memory policy; None until the run resolves it (``Agent._prepare_run`` at the latest).
    memory_policy: MemoryPolicy | None = None
    retrieval_mode: RetrievalMode | None = None
    # Whether memory is on for the run, resolved from the user's settings by the run's entry point.
    memory_enabled: bool = field(kw_only=True)
    structured_preview: bool = field(default=False, kw_only=True)
    chat_search_enabled: bool = field(default=False, kw_only=True)
    archival_recall_items: list[dict[str, Any]] = field(default_factory=list)
    artifact_viewer_id: str | None = None
    knowledge_bases: list[str] | None = None
    knowledge_base_scope: KnowledgeBaseScopeProjection | None = None
    skills: list[str] | None = None
    # Extension API v1 name. A preview runs through its evaluation's proposed setup, so a value here is refused.
    skill_preview: SkillPreviewDefinition | None = None
    artifacts: list[str] | None = None
    tool_approval_policies: str | dict[str, list[str]] | None = None
    # Tools the automation's owner pre-authorized for this unattended run (effective grants only).
    owner_pre_authorized_tools: list[str] | None = None
    automated: bool = False
    interactive_client: bool | None = None
    # The background job id of the delegated run this context belongs to. Set
    # only for a background (non-blocking) child; never inherited by its own
    # children, so background-only tools are offered in exactly that run.
    background_task_id: str | None = None
    origin_type: str | None = None
    origin_surface: str | None = None
    # A received agent update retains its causal wake budget through tools and delegated work.
    agent_message_chain_id: str | None = None
    eval_environment: str | None = None
    eval_tool_mocks: list[dict[str, Any]] = field(default_factory=list)
    tool_effects_mode: Literal["live", "isolated"] = "live"
    prompt_block_overrides: dict[str, PromptBlockDefinition] = field(default_factory=dict)
    db_prompt_block_rows: list[PromptBlockDefinition] = field(default_factory=list)
    context_snapshots: dict[str, dict[str, str] | None] = field(default_factory=dict)
    context_blocks_injected: list[str] = field(default_factory=list)
    prepared_runtime_prompt_block_names: list[str] = field(default_factory=list)
    user_prompt_prefix_blocks: list[str] = field(default_factory=list)
    user_prompt_reminder_blocks: list[str] = field(default_factory=list)
    preparation_timings_ms: dict[str, float] = field(default_factory=dict)
    latency_timings_ms: dict[str, float] = field(default_factory=dict)
    # Set by chat preparation when a memory checkpoint made it send a *window*
    # of the conversation (``min_seq=covered_until_seq`` plus a synthesized
    # summary) instead of the full history. Request-scoped telemetry for the
    # LLM request snapshot, which cannot make a root-rebuild fidelity claim
    # about a windowed array; deliberately not part of the async-job payload,
    # because a re-prepared job resolves its own window.
    history_windowed: bool = False
    # Set by chat preparation for a failed-turn retry: the persisted user
    # message the run answers in place (it stays in history before the failed
    # attempt's retained tool results). Root-turn only; deliberately not part of
    # the async-job payload, so no child or follow-up inherits it.
    recovered_user_message_seq: int | None = None
    goal_mode_active: bool = False
    goal_unattended: bool = False
    goal_autonomy: GoalAutonomy | None = None
    agent_response_preferences: dict[str, Any] = field(default_factory=dict)
    budget_context: BudgetContext | None = None
    slide_context: AutomaticSlideContext | None = None
    # The conversation scope's stored system prompt, loaded before prompt blocks are built. ``None`` means this
    # request renders the scope's system prompt, so its system-placed blocks are built and must not fail silently.
    stored_system_prompt: StoredSystemPrompt | None = None
    # True when this context carries the acting user's full identity and configuration (chat preparation). Only such
    # a context may store a conversation scope's first rendered system prompt; any other run renders it for itself.
    stores_system_prompt: bool = False
    # ``request_scope_digest`` of the chat request this run serves; part of every stored-prompt scope key it uses.
    system_prompt_request_scope: str | None = None
    # Captured from the tenant DB before first render; never restored from queued input.
    core_memory_withdrawal_revision: str | None = None
    system_prompt_configuration_sha256: str | None = None

    def __post_init__(self) -> None:
        self.user_company = _optional_string(self.user_company, "user_company")
        self.user_timezone = _optional_string(self.user_timezone, "user_timezone")
        self.user_name = _optional_string(self.user_name, "user_name")
        self.user_email = _optional_string(self.user_email, "user_email")
        self.user_title = _optional_string(self.user_title, "user_title")
        self.user_department = _optional_string(self.user_department, "user_department")
        self.user_is_manager = _bool_or_default(self.user_is_manager, "user_is_manager", default=False)
        self.personalization = _string_dict(self.personalization, "personalization")
        self.system_prompt_override = _optional_string(self.system_prompt_override, "system_prompt_override")
        self.agent_invocation_mode = _optional_agent_invocation_mode(self.agent_invocation_mode)
        self.replace_runtime_prompt_blocks(self.runtime_prompt_blocks)
        self.prompt_configs = _mapping_copy(self.prompt_configs, "prompt_configs")
        self.memory_policy = _optional_memory_policy(self.memory_policy)
        if self.retrieval_mode is not None:
            self.retrieval_mode = validate_retrieval_mode(self.retrieval_mode)
        self.memory_enabled = _required_bool(self.memory_enabled, "memory_enabled")
        self.structured_preview = _required_bool(self.structured_preview, "structured_preview")
        self.chat_search_enabled = _required_bool(self.chat_search_enabled, "chat_search_enabled")
        self.set_archival_recall_items(self.archival_recall_items)
        self.artifact_viewer_id = _optional_string(self.artifact_viewer_id, "artifact_viewer_id")
        self.knowledge_bases = _optional_exact_string_list(self.knowledge_bases, "knowledge_bases")
        self.knowledge_base_scope = _optional_knowledge_base_scope(self.knowledge_base_scope)
        self.skills = _optional_exact_string_list(self.skills, "skills")
        if self.skill_preview is not None:
            raise ValueError("A skill preview runs through its evaluation's proposed setup")
        self.artifacts = _optional_exact_string_list(self.artifacts, "artifacts")
        self.tool_approval_policies = _tool_approval_policies(self.tool_approval_policies)
        self.owner_pre_authorized_tools = _optional_exact_string_list(
            self.owner_pre_authorized_tools, "owner_pre_authorized_tools"
        )
        self.automated = _bool_or_default(self.automated, "automated", default=False)
        self.interactive_client = _optional_bool(self.interactive_client, "interactive_client")
        self.background_task_id = _optional_string(self.background_task_id, "background_task_id")
        self.origin_type = _optional_string(self.origin_type, "origin_type")
        self.origin_surface = _optional_string(self.origin_surface, "origin_surface")
        self.agent_message_chain_id = _optional_string(self.agent_message_chain_id, "agent_message_chain_id")
        self.eval_environment = _optional_string(self.eval_environment, "eval_environment")
        if self.tool_effects_mode not in {"live", "isolated"}:
            raise ValueError("Invalid tool effects mode")

        self.eval_tool_mocks = [
            EvaluationToolMock.model_validate(item).model_dump(mode="json") for item in self.eval_tool_mocks
        ]
        self.set_prompt_block_overrides(self.prompt_block_overrides)
        self.set_db_prompt_block_rows(self.db_prompt_block_rows)
        self.set_context_snapshots(self.context_snapshots)
        self.set_context_blocks_injected(self.context_blocks_injected)
        self.set_prepared_runtime_prompt_block_names(self.prepared_runtime_prompt_block_names)
        self.user_prompt_prefix_blocks = _exact_string_list_or_empty(
            self.user_prompt_prefix_blocks,
            "user_prompt_prefix_blocks",
        )
        self.user_prompt_reminder_blocks = _exact_string_list_or_empty(
            self.user_prompt_reminder_blocks,
            "user_prompt_reminder_blocks",
        )
        self.preparation_timings_ms = _number_mapping_copy(
            self.preparation_timings_ms,
            "preparation_timings_ms",
        )
        self.latency_timings_ms = _number_mapping_copy(
            self.latency_timings_ms,
            "latency_timings_ms",
        )
        self.history_windowed = _bool_or_default(self.history_windowed, "history_windowed", default=False)
        if self.recovered_user_message_seq is not None and (
            type(self.recovered_user_message_seq) is not int or self.recovered_user_message_seq < 0
        ):
            raise ValueError("Runtime context field 'recovered_user_message_seq' must be a non-negative integer")
        self.goal_mode_active = _bool_or_default(self.goal_mode_active, "goal_mode_active", default=False)
        self.goal_unattended = _bool_or_default(self.goal_unattended, "goal_unattended", default=False)
        self.goal_autonomy = _optional_goal_autonomy(self.goal_autonomy)
        self.set_agent_response_preferences(self.agent_response_preferences)
        self.budget_context = _optional_budget_context(self.budget_context)
        if self.slide_context is not None:
            self.slide_context = AutomaticSlideContext.model_validate(self.slide_context)
        self.stores_system_prompt = _bool_or_default(self.stores_system_prompt, "stores_system_prompt", default=False)
        self.system_prompt_request_scope = _optional_string(
            self.system_prompt_request_scope, "system_prompt_request_scope"
        )
        self.core_memory_withdrawal_revision = _optional_string(
            self.core_memory_withdrawal_revision, "core_memory_withdrawal_revision"
        )
        self.system_prompt_configuration_sha256 = _optional_string(
            self.system_prompt_configuration_sha256, "system_prompt_configuration_sha256"
        )
        if self.stored_system_prompt is not None and not isinstance(self.stored_system_prompt, StoredSystemPrompt):
            raise ValueError("Runtime context field 'stored_system_prompt' must be a StoredSystemPrompt")

    @classmethod
    def from_payload(cls, payload: Mapping[str, Any] | None) -> RuntimeContext:
        """Parse the serialized async-job payload into the runtime contract.

        A job queued without a request context ran with no resolved memory consent, so it restores with memory off.
        A payload without ``memory_enabled`` was serialized when the field was written only when false.
        """
        if payload is None:
            return cls(memory_enabled=False)
        raw_payload = dict(payload)
        raw_payload.setdefault("memory_enabled", True)
        for retired_field in RETIRED_RUNTIME_CONTEXT_FIELDS:
            raw_payload.pop(retired_field, None)
        non_string_keys = [key for key in raw_payload if not isinstance(key, str)]
        if non_string_keys:
            raise ValueError("Runtime context field names must be strings")
        unknown_keys = sorted(set(raw_payload) - _RUNTIME_CONTEXT_FIELD_NAMES)
        if unknown_keys:
            raise ValueError(f"Unexpected runtime context fields: {', '.join(unknown_keys)}")
        return cls(**raw_payload)

    def copy(self) -> RuntimeContext:
        copied = RuntimeContext.from_payload(self.to_payload())
        # The stored prompt is not part of the async-job payload: a queued run reads it again by its scope key.
        copied.structured_preview = self.structured_preview
        copied.stored_system_prompt = self.stored_system_prompt
        copied.core_memory_withdrawal_revision = self.core_memory_withdrawal_revision
        copied.system_prompt_configuration_sha256 = self.system_prompt_configuration_sha256
        copied.mcp_runtime_cache = self.mcp_runtime_cache
        copied.oauth_continuation_authority = self.oauth_continuation_authority
        return copied

    def require_memory_policy(self) -> MemoryPolicy:
        if self.memory_policy is None:
            raise ValueError("Runtime context field 'memory_policy' is required for agent prompt assembly")
        return self.memory_policy

    def require_agent_invocation_mode(self) -> AgentInvocationMode:
        if self.agent_invocation_mode is None:
            raise ValueError("Runtime context field 'agent_invocation_mode' is required for agent prompt assembly")
        return self.agent_invocation_mode

    def to_payload(self) -> dict[str, Any]:
        """Serialize the runtime contract for async-job metadata."""
        context = self._validated()
        payload: dict[str, Any] = {}
        for key in (
            "user_company",
            "user_timezone",
            "user_name",
            "user_email",
            "user_title",
            "user_department",
        ):
            _set_optional(payload, key, getattr(context, key))
        if context.user_is_manager:
            payload["user_is_manager"] = True
        for key in ("personalization", "system_prompt_override"):
            _set_optional(payload, key, getattr(context, key))
        if context.agent_invocation_mode is not None:
            payload["agent_invocation_mode"] = context.agent_invocation_mode.value
        for key in (
            "runtime_prompt_blocks",
            "prompt_configs",
            "retrieval_mode",
            "archival_recall_items",
            "artifact_viewer_id",
            "context_snapshots",
            "context_blocks_injected",
            "prepared_runtime_prompt_block_names",
            "user_prompt_prefix_blocks",
            "user_prompt_reminder_blocks",
            "preparation_timings_ms",
            "latency_timings_ms",
            "agent_response_preferences",
        ):
            _set_optional(payload, key, getattr(context, key))
        if context.prompt_block_overrides:
            payload["prompt_block_overrides"] = {
                name: override.model_dump(mode="json", include=_PROMPT_BLOCK_DEFINITION_FIELDS)
                for name, override in context.prompt_block_overrides.items()
            }
        if context.db_prompt_block_rows:
            payload["db_prompt_block_rows"] = [
                row.model_dump(mode="json", include=_PROMPT_BLOCK_DEFINITION_FIELDS)
                for row in context.db_prompt_block_rows
            ]
        if context.goal_mode_active:
            payload["goal_mode_active"] = True
        if context.slide_context is not None:
            payload["slide_context"] = context.slide_context.model_dump()
        if context.stores_system_prompt:
            payload["stores_system_prompt"] = True
        _set_optional(payload, "system_prompt_request_scope", context.system_prompt_request_scope)
        if context.goal_unattended:
            payload["goal_unattended"] = True
        if context.goal_autonomy is not None:
            payload["goal_autonomy"] = context.goal_autonomy
        if context.budget_context is not None:
            payload["budget_context"] = context.budget_context.model_dump(
                mode="json",
                by_alias=True,
                exclude_none=True,
            )
        if context.memory_policy is not None:
            payload["memory_policy"] = context.memory_policy.model_dump()
        payload["memory_enabled"] = context.memory_enabled
        payload["chat_search_enabled"] = context.chat_search_enabled
        if context.automated:
            payload["automated"] = True
        if context.interactive_client is not None:
            payload["interactive_client"] = context.interactive_client
        _set_optional(payload, "background_task_id", context.background_task_id)
        _set_optional(payload, "origin_type", context.origin_type)
        _set_optional(payload, "origin_surface", context.origin_surface)
        _set_optional(payload, "agent_message_chain_id", context.agent_message_chain_id)
        _set_optional(payload, "eval_environment", context.eval_environment)
        if context.eval_tool_mocks:
            payload["eval_tool_mocks"] = context.eval_tool_mocks
        if context.tool_effects_mode != "live":
            payload["tool_effects_mode"] = context.tool_effects_mode
        if context.knowledge_base_scope is not None:
            payload["knowledge_base_scope"] = context.knowledge_base_scope.to_payload()
        for key in ("knowledge_bases", "skills", "artifacts", "tool_approval_policies", "owner_pre_authorized_tools"):
            value = getattr(context, key)
            if value is not None:
                payload[key] = value
        return payload

    def _validated(self) -> RuntimeContext:
        return type(self)(**{field_info.name: getattr(self, field_info.name) for field_info in fields(self)})

    def replace_runtime_prompt_blocks(self, blocks: Mapping[str, Any] | None) -> None:
        raw_blocks = _mapping_copy(blocks, "runtime_prompt_blocks")
        runtime_blocks: dict[str, str] = {}
        for key, value in raw_blocks.items():
            block_name = _runtime_prompt_block_name(key)
            if not isinstance(value, str):
                raise ValueError(f"Runtime context field 'runtime_prompt_blocks.{key}' must be a string")
            if not value:
                raise ValueError(f"Runtime context field 'runtime_prompt_blocks.{key}' cannot be empty")
            if value != value.strip():
                raise ValueError(
                    f"Runtime context field 'runtime_prompt_blocks.{key}' cannot include surrounding whitespace"
                )
            runtime_blocks[block_name] = value
        self.runtime_prompt_blocks = runtime_blocks

    def add_runtime_prompt_block(self, name: str, content: str) -> None:
        block_name = _runtime_prompt_block_name(name)
        if not isinstance(content, str):
            raise ValueError(f"Runtime context field 'runtime_prompt_blocks.{name}' must be a string")
        if not content:
            raise ValueError(f"Runtime context field 'runtime_prompt_blocks.{name}' cannot be empty")
        if content != content.strip():
            raise ValueError(
                f"Runtime context field 'runtime_prompt_blocks.{name}' cannot include surrounding whitespace"
            )
        self.runtime_prompt_blocks[block_name] = content

    def add_user_prompt_blocks(self, *, prefixes: list[str] | None = None, reminders: list[str] | None = None) -> None:
        self.user_prompt_prefix_blocks.extend(
            _exact_string_list_or_empty(prefixes, "user_prompt_prefix_blocks", allow_none=True)
        )
        self.user_prompt_reminder_blocks.extend(
            _exact_string_list_or_empty(reminders, "user_prompt_reminder_blocks", allow_none=True)
        )

    def set_prompt_block_overrides(
        self, overrides: Mapping[str, PromptBlockDefinition | Mapping[str, Any]] | None
    ) -> None:
        """Keep typed overrides; a serialized async-job payload carries them as JSON objects."""
        self.prompt_block_overrides = {
            name: PromptBlockDefinition.model_validate(override) if isinstance(override, Mapping) else override
            for name, override in _mapping_copy(overrides, "prompt_block_overrides").items()
        }

    def set_db_prompt_block_rows(self, rows: list[PromptBlockDefinition] | list[Mapping[str, Any]] | None) -> None:
        """Keep typed rows; a serialized async-job payload carries them as JSON objects."""
        if rows is None:
            self.db_prompt_block_rows = []
            return
        if not isinstance(rows, list):
            raise ValueError("Runtime context field 'db_prompt_block_rows' must be a list")
        self.db_prompt_block_rows = [
            PromptBlockDefinition.model_validate(row) if isinstance(row, Mapping) else row for row in rows
        ]

    def set_context_snapshots(self, snapshots: Mapping[str, Mapping[str, str] | None] | None) -> None:
        self.context_snapshots = _snapshot_mapping(snapshots, "context_snapshots")

    def set_context_blocks_injected(self, block_names: list[str]) -> None:
        self.context_blocks_injected = _exact_string_list_or_empty(block_names, "context_blocks_injected")

    def set_prepared_runtime_prompt_block_names(self, block_names: list[str]) -> None:
        self.prepared_runtime_prompt_block_names = _unique_exact_string_list_or_empty(
            block_names,
            "prepared_runtime_prompt_block_names",
        )

    def strip_prepared_prompt_state(self) -> None:
        """Remove agent-prepared prompt state before reusing context for another agent."""
        prepared = set(self.prepared_runtime_prompt_block_names)
        if prepared:
            self.replace_runtime_prompt_blocks(
                {name: content for name, content in self.runtime_prompt_blocks.items() if name not in prepared}
            )
            self.set_context_blocks_injected([name for name in self.context_blocks_injected if name not in prepared])
            prepared_tags = {f"<{name}>" for name in prepared}
            self.user_prompt_prefix_blocks = _exclude_prompt_blocks_by_opening_tag(
                self.user_prompt_prefix_blocks,
                prepared_tags,
            )
            self.user_prompt_reminder_blocks = _exclude_prompt_blocks_by_opening_tag(
                self.user_prompt_reminder_blocks,
                prepared_tags,
            )
        self.set_prepared_runtime_prompt_block_names([])

    def for_child_agent(self) -> RuntimeContext:
        """Copy context while removing state that belongs only to the parent agent."""
        child = self.copy()
        child.agent_invocation_mode = AgentInvocationMode.DELEGATED
        child.retrieval_mode = None
        child.slide_context = None
        child.user_prompt_prefix_blocks = _exclude_prompt_blocks_by_opening_tag(
            child.user_prompt_prefix_blocks, {"<delegated_knowledge>"}
        )
        # Targeted shared rows are rebuilt from the child's scoped DB rows.
        child.set_prompt_block_overrides(
            {
                name: override
                for name, override in child.prompt_block_overrides.items()
                if override.owner_agent_id is None and not override.agents
            }
        )
        child.background_task_id = None
        child.stored_system_prompt = None
        child.core_memory_withdrawal_revision = None
        child.system_prompt_configuration_sha256 = None
        child.system_prompt_override = None
        # The parent's turn-only blocks describe the parent's turn; a child renders its own override block.
        child.replace_runtime_prompt_blocks(
            {
                name: content
                for name, content in child.runtime_prompt_blocks.items()
                if name not in {"local_date", "response_preferences_override"}
            }
        )
        # User profile context belongs to the directly invoked agent. A parent
        # must explicitly include any relevant user facts in its delegation
        # payload; delegated children must not inherit ambient personalization.
        child.personalization = None
        child.strip_prepared_prompt_state()
        child.set_archival_recall_items([item for item in child.archival_recall_items if item["scope"] == "user"])
        child.user_prompt_reminder_blocks = _exclude_prompt_blocks_by_opening_tag(
            child.user_prompt_reminder_blocks,
            {"<archival_memory>", "<past_conversations>", "<artifact_view>", "<resource_catalog_update "},
        )
        return child

    def prompt_config_for(self, agent_id: str | None) -> dict[str, Any] | None:
        if not agent_id:
            return None
        config = self.prompt_configs.get(agent_id)
        return dict(config) if isinstance(config, Mapping) else None

    def set_agent_response_preferences(self, preferences: Mapping[str, Any] | None) -> None:
        self.agent_response_preferences = _mapping_copy(preferences, "agent_response_preferences")

    def set_memory_policy(self, memory_policy: MemoryPolicy) -> None:
        if not isinstance(memory_policy, MemoryPolicy):
            raise ValueError("Runtime context field 'memory_policy' must be a MemoryPolicy")
        self.memory_policy = memory_policy

    def set_archival_recall_items(self, items: list[dict[str, Any]] | None) -> None:
        self.archival_recall_items = _archival_recall_items(items)


_RUNTIME_CONTEXT_FIELD_NAMES = frozenset(
    field_info.name
    for field_info in fields(RuntimeContext)
    if field_info.name
    not in {
        "core_memory_withdrawal_revision",
        "system_prompt_configuration_sha256",
        "skill_preview",
        "mcp_runtime_cache",
        "oauth_continuation_authority",
    }
)
_PROMPT_BLOCK_DEFINITION_FIELDS: set[str] = set(PromptBlockDefinition.model_fields)  # pydantic types include= as set


def _set_optional(payload: dict[str, Any], key: str, value: Any) -> None:
    if value:
        payload[key] = value


def _exclude_prompt_blocks_by_opening_tag(blocks: list[str], opening_tags: set[str]) -> list[str]:
    return [block for block in blocks if not any(block.startswith(tag) for tag in opening_tags)]


def _optional_string(value: Any, field_name: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"Runtime context field '{field_name}' must be a string")
    return value


def _optional_bool(value: Any, field_name: str) -> bool | None:
    if value is None:
        return None
    if not isinstance(value, bool):
        raise ValueError(f"Runtime context field '{field_name}' must be a boolean")
    return value


def _optional_budget_context(value: Any) -> BudgetContext | None:
    if value is None:
        return None
    if isinstance(value, BudgetContext):
        return value
    try:
        return BudgetContext.model_validate(value)
    except ValueError as exc:
        raise ValueError("Runtime context field 'budget_context' is invalid") from exc


def _optional_knowledge_base_scope(value: Any) -> KnowledgeBaseScopeProjection | None:
    if value is None:
        return None
    if isinstance(value, KnowledgeBaseScopeProjection):
        return value
    try:
        return KnowledgeBaseScopeProjection.from_payload(value)
    except ValueError as exc:
        raise ValueError("Runtime context field 'knowledge_base_scope' is invalid") from exc


def _archival_recall_items(value: Any) -> list[dict[str, Any]]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise ValueError("Runtime context field 'archival_recall_items' must be a list")

    recall_items: list[dict[str, Any]] = []
    expected_keys = {"id", "content", "source_conversation_id", "scope", "agent_id"}
    for index, raw_item in enumerate(value):
        if not isinstance(raw_item, Mapping):
            raise ValueError(f"Runtime context field 'archival_recall_items[{index}]' must be an object")
        actual_keys = set(raw_item)
        if actual_keys != expected_keys:
            raise ValueError(
                f"Runtime context archival recall item fields must be exactly: {', '.join(sorted(expected_keys))}"
            )
        item_id = raw_item["id"]
        content = raw_item["content"]
        source_conversation_id = raw_item["source_conversation_id"]
        scope = raw_item["scope"]
        agent_id = raw_item["agent_id"]
        if not isinstance(item_id, str) or not item_id or item_id != item_id.strip():
            raise ValueError(f"Runtime context field 'archival_recall_items[{index}].id' must be a trimmed string")
        if not isinstance(content, str) or not content.strip():
            raise ValueError(
                f"Runtime context field 'archival_recall_items[{index}].content' must be a nonblank string"
            )
        if source_conversation_id is not None and (
            not isinstance(source_conversation_id, str)
            or not source_conversation_id
            or source_conversation_id != source_conversation_id.strip()
        ):
            raise ValueError(
                f"Runtime context field 'archival_recall_items[{index}].source_conversation_id' "
                "must be a trimmed string or null"
            )
        if scope not in {"user", "agent"}:
            raise ValueError(f"Runtime context field 'archival_recall_items[{index}].scope' must be user or agent")
        if scope == "user" and agent_id is not None:
            raise ValueError(
                f"Runtime context field 'archival_recall_items[{index}].agent_id' must be null for user scope"
            )
        if scope == "agent" and (not isinstance(agent_id, str) or not agent_id or agent_id != agent_id.strip()):
            raise ValueError(
                f"Runtime context field 'archival_recall_items[{index}].agent_id' "
                "must be a trimmed string for agent scope"
            )
        recall_items.append(
            {
                "id": item_id,
                "content": content,
                "source_conversation_id": source_conversation_id,
                "scope": scope,
                "agent_id": agent_id,
            }
        )
    return recall_items


def _bool_or_default(value: Any, field_name: str, *, default: bool) -> bool:
    if value is None:
        return default
    parsed = _optional_bool(value, field_name)
    return default if parsed is None else parsed


def _required_bool(value: Any, field_name: str) -> bool:
    if not isinstance(value, bool):
        raise ValueError(f"Runtime context field '{field_name}' must be a boolean")
    return value


def _optional_memory_policy(value: Any) -> MemoryPolicy | None:
    """Keep the typed policy; a serialized async-job payload carries it as a JSON object."""
    if value is None or isinstance(value, MemoryPolicy):
        return value
    if not isinstance(value, Mapping):
        raise ValueError("Runtime context field 'memory_policy' must be a MemoryPolicy or an object")
    return MemoryPolicy.model_validate(value)


def _optional_goal_autonomy(value: Any) -> GoalAutonomy | None:
    if value is None:
        return None
    return validate_goal_autonomy(value, field_name="Runtime context field 'goal_autonomy'")


def _optional_agent_invocation_mode(value: Any) -> AgentInvocationMode | None:
    if value is None:
        return None
    if isinstance(value, AgentInvocationMode):
        return value
    if isinstance(value, str):
        try:
            return AgentInvocationMode(value)
        except ValueError as exc:
            raise ValueError(
                "Runtime context field 'agent_invocation_mode' must be exactly 'direct' or 'delegated'"
            ) from exc
    raise ValueError("Runtime context field 'agent_invocation_mode' must be a string")


def _mapping_copy(value: Any, field_name: str) -> dict[str, Any]:
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise ValueError(f"Runtime context field '{field_name}' must be an object")
    copied: dict[str, Any] = {}
    for key, item in value.items():
        if not isinstance(key, str):
            raise ValueError(f"Runtime context field '{field_name}' keys must be strings")
        copied[key] = item
    return copied


def _runtime_prompt_block_name(value: Any) -> str:
    if not isinstance(value, str):
        raise ValueError("Runtime context field 'runtime_prompt_blocks' keys must be strings")
    if not value.strip():
        raise ValueError("Runtime context field 'runtime_prompt_blocks' keys must be non-empty strings")
    if not is_unpadded_str(value):
        raise ValueError("Runtime context field 'runtime_prompt_blocks' keys must not include surrounding whitespace")
    return value


def _optional_mapping_copy(value: Any, field_name: str) -> dict[str, Any] | None:
    copied = _mapping_copy(value, field_name)
    return copied or None


def _json_safe_value(value: Any, field_name: str) -> Any:
    if value is None or isinstance(value, str | int | float | bool):
        return value
    if isinstance(value, datetime | date):
        return value.isoformat()
    if isinstance(value, list):
        return [_json_safe_value(item, f"{field_name}[{index}]") for index, item in enumerate(value)]
    if isinstance(value, Mapping):
        return _json_safe_mapping(value, field_name)
    raise ValueError(f"Runtime context field '{field_name}' must be JSON-serializable")


def _json_safe_mapping(value: Mapping[str, Any], field_name: str) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise ValueError(f"Runtime context field '{field_name}' must be an object")
    copied: dict[str, Any] = {}
    for key, item in value.items():
        if not isinstance(key, str):
            raise ValueError(f"Runtime context field '{field_name}' keys must be strings")
        copied[key] = _json_safe_value(item, f"{field_name}.{key}")
    return copied


def _tool_approval_policies(value: Any) -> str | dict[str, list[str]] | None:
    if value is None:
        return None
    if isinstance(value, str):
        if value not in {"always", "never"}:
            raise ValueError("Runtime context field 'tool_approval_policies' must be 'always' or 'never'")
        return value
    raw = _mapping_copy(value, "tool_approval_policies")
    unsupported = sorted(set(raw) - {"always", "never"})
    if unsupported:
        raise ValueError(
            "Runtime context field 'tool_approval_policies' has unsupported keys: " + ", ".join(unsupported)
        )
    policy: dict[str, list[str]] = {}
    for key in ("always", "never"):
        if key not in raw:
            continue
        policy[key] = _exact_string_list(raw[key], f"tool_approval_policies.{key}")
    if not policy:
        raise ValueError("Runtime context field 'tool_approval_policies' must include 'always' or 'never'")
    conflicts = sorted(set(policy.get("always", [])) & set(policy.get("never", [])))
    if conflicts:
        raise ValueError(
            "Runtime context field 'tool_approval_policies' has conflicting tool names: " + ", ".join(conflicts)
        )
    return policy


def _number_mapping_copy(value: Any, field_name: str) -> dict[str, float]:
    raw = _mapping_copy(value, field_name)
    copied: dict[str, float] = {}
    for key, item in raw.items():
        if isinstance(item, bool) or not isinstance(item, int | float):
            raise ValueError(f"Runtime context field '{field_name}.{key}' must be a number")
        copied[key] = float(item)
    return copied


def _snapshot_mapping(value: Any, field_name: str) -> dict[str, dict[str, str] | None]:
    raw = _mapping_copy(value, field_name)
    snapshots: dict[str, dict[str, str] | None] = {}
    for key, item in raw.items():
        if item is None:
            snapshots[key] = None
            continue
        if not isinstance(item, Mapping):
            raise ValueError(f"Runtime context field '{field_name}.{key}' must be an object or null")
        snapshot: dict[str, str] = {}
        for name, text in item.items():
            if not isinstance(name, str):
                raise ValueError(f"Runtime context field '{field_name}.{key}' keys must be strings")
            if not isinstance(text, str):
                raise ValueError(f"Runtime context field '{field_name}.{key}.{name}' must be a string")
            snapshot[name] = text
        snapshots[key] = snapshot
    return snapshots


def _string_dict(value: Any, field_name: str) -> dict[str, str] | None:
    raw = _optional_mapping_copy(value, field_name)
    if raw is None:
        return None
    strings: dict[str, str] = {}
    for key, item in raw.items():
        if not isinstance(item, str):
            raise ValueError(f"Runtime context field '{field_name}.{key}' must be a string")
        strings[key] = item
    return strings


def _exact_string_list_or_empty(
    values: Any,
    field_name: str,
    *,
    allow_none: bool = False,
) -> list[str]:
    if values is None and allow_none:
        return []
    if not isinstance(values, list):
        raise ValueError(f"Runtime context field '{field_name}' must be a list")
    names: list[str] = []
    for index, value in enumerate(values):
        if not isinstance(value, str):
            raise ValueError(f"Runtime context field '{field_name}[{index}]' must be a string")
        if not value:
            raise ValueError(f"Runtime context field '{field_name}[{index}]' cannot be empty")
        if value != value.strip():
            raise ValueError(f"Runtime context field '{field_name}[{index}]' cannot include surrounding whitespace")
        names.append(value)
    return names


def _unique_exact_string_list_or_empty(values: Any, field_name: str) -> list[str]:
    names = _exact_string_list_or_empty(values, field_name)
    seen: set[str] = set()
    for name in names:
        if name in seen:
            raise ValueError(f"Runtime context field '{field_name}' contains duplicate value {name!r}")
        seen.add(name)
    return names


def _exact_string_list(values: Any, field_name: str) -> list[str]:
    if not isinstance(values, list):
        raise ValueError(f"Runtime context field '{field_name}' must be a list")
    names: list[str] = []
    for index, value in enumerate(values):
        if not isinstance(value, str):
            raise ValueError(f"Runtime context field '{field_name}[{index}]' must be a string")
        if not value:
            raise ValueError(f"Runtime context field '{field_name}[{index}]' cannot be empty")
        if value != value.strip():
            raise ValueError(f"Runtime context field '{field_name}[{index}]' cannot include surrounding whitespace")
        names.append(value)
    if not names:
        raise ValueError(f"Runtime context field '{field_name}' cannot be empty")
    return names


def _optional_exact_string_list(values: Any, field_name: str) -> list[str] | None:
    if values is None:
        return None
    if not isinstance(values, list):
        raise ValueError(f"Runtime context field '{field_name}' must be a list")
    names: list[str] = []
    for index, value in enumerate(values):
        if not isinstance(value, str):
            raise ValueError(f"Runtime context field '{field_name}[{index}]' must be a string")
        if not value:
            raise ValueError(f"Runtime context field '{field_name}[{index}]' cannot be empty")
        if value != value.strip():
            raise ValueError(f"Runtime context field '{field_name}[{index}]' cannot include surrounding whitespace")
        names.append(value)
    return names


@dataclass(frozen=True, slots=True)
class ToolExecutionContext:
    """Stable call coordinates for one tool invocation."""

    call_id: str
    # Native asynchronous transports return a receipt unless a caller requests the reply.
    blocking: bool = field(default=False, kw_only=True)
    # Set by Tool.run for the logical call, stable over approval and worker attempts.
    idempotency_key: str | None = None
    parent_call_id: str | None = None
    root_call_id: str | None = None
    # Local token budget for the receiving model; absent outside an agent run.
    result_model: str | None = None
    result_budget_tokens: int | None = None
    # The background job id when the calling agent is a background (non-blocking)
    # delegated child; ``None`` in root and blocking runs.
    background_task_id: str | None = None
    # Set by ``Tool.run`` only after the user approved this call on its approval card.
    user_approved: bool = False
    # Executor-owned consumed/current round and bounded policy counters. This
    # is not request input and contains no transcript or provider history.
    turn_budget_checkpoint: Mapping[str, int | bool] | None = None
    approved_evidence: ToolApprovalEvidence | None = field(default=None, repr=False)
    # The running tool's declared operation, set by ``Tool.run``; host write helpers require write or egress.
    operation: ToolOperation = "read"
    # The user gave or reviewed this call's arguments directly (a direct tool run, an artifact action), so no
    # model chose them and execution safety does not ask again.
    arguments_from_user: bool = False


@dataclass(frozen=True, slots=True)
class ToolConversationContext:
    """Conversation coordinates and the visible history at dispatch time."""

    conversation_id: str | None = None
    message_id: str | None = None
    history: tuple[Mapping[str, Any], ...] = ()


@dataclass(frozen=True, slots=True)
class ToolPrincipalContext:
    """Authenticated tenant, user, and executing-agent identity.

    ``user_id`` is the canonical principal id of whoever the call runs for. ``account_user_id`` is that id when it
    names a person's own account: the human principal every sign-in method resolves to (web, auth-service
    delegation, and a Slack or Teams member linked to their account). A service principal or an unlinked Slack or
    Teams member leaves it ``None``. ``user_email`` and ``user_display_name`` come from the authenticated human
    principal's credential (for a Slack or Teams turn, the workspace profile); a principal without them, such as
    a background worker, leaves them ``None``.
    """

    agent_id: str | None = None
    tenant_id: str | None = None
    user_id: str | None = None
    account_user_id: str | None = None
    user_email: str | None = None
    user_display_name: str | None = None


@dataclass(frozen=True, slots=True)
class ToolResourceScopes:
    """Already-resolved resource allowlists for the current run."""

    knowledge_bases: tuple[str, ...] | None = None
    knowledge_base_scope: KnowledgeBaseScopeProjection | None = None
    skills: tuple[str, ...] | None = None
    artifacts: tuple[str, ...] | None = None


@dataclass(frozen=True, slots=True)
class ToolClientContext:
    """Request capabilities that may affect safe tool behavior."""

    interactive: bool = True
    automated: bool = False
    origin_type: str | None = None
    agent_message_chain_id: str | None = None
    goal_mode_active: bool = False
    goal_unattended: bool = False
    goal_autonomy: GoalAutonomy | None = None
    artifact_viewer_id: str | None = None
    tool_approval_policies: str | Mapping[str, tuple[str, ...]] | None = None
    owner_pre_authorized_tools: tuple[str, ...] = ()
    eval_environment: str | None = None
    eval_tool_mocks: list[dict[str, Any]] = field(default_factory=list)
    tool_effects_mode: Literal["live", "isolated"] = "live"
    timezone: str | None = None
    """The requesting user's IANA timezone (``RuntimeContext.user_timezone``); None for runs that sent none."""


@dataclass(frozen=True, slots=True)
class ToolRuntimeContext:
    """The only hidden dependency-injection contract exposed to tool functions."""

    execution: ToolExecutionContext
    # The run's resolved memory policy (``effective_memory_policy``). None only for a call outside an agent's
    # policy: an artifact tool action, or a queued call whose stored snapshot predates the policy.
    memory_policy: MemoryPolicy | None
    # Whether saved memory is available to the run; past-chat access has its own permission.
    memory_enabled: bool
    chat_search_enabled: bool = field(default=False, kw_only=True)
    conversation: ToolConversationContext = field(default_factory=ToolConversationContext)
    identity: ToolPrincipalContext = field(default_factory=ToolPrincipalContext)
    resources: ToolResourceScopes = field(default_factory=ToolResourceScopes)
    client: ToolClientContext = field(default_factory=ToolClientContext)
    budget_context: BudgetContext | None = None
    cancellation_token: asyncio.Event | None = field(default=None, repr=False)
    # Conversation rows this call published or consumed outside its executor's seq block.
    # The executor orders subsequent writes after them; this never enters a tool result.
    observed_seqs: list[int] = field(default_factory=list, repr=False, compare=False)
    oauth_continuation_authority: _OAuthContinuationAuthority | None = field(default=None, repr=False, compare=False)
    mcp_runtime_cache: McpRuntimeCache = field(default_factory=McpRuntimeCache, repr=False, compare=False)
    # The connected accounts a tool declared with ``requires=``, bound by ``Tool`` for one execution from this
    # context's principal. ``None`` for a tool without connection requirements; never serialized.
    connections: ToolConnections | None = field(default=None, repr=False, compare=False)

    def mcp_cache_key(self, server_id: str) -> CacheKey:
        """Scope each server lookup to the actor, executing agent and root turn."""
        return (
            self.identity.tenant_id,
            self.identity.user_id,
            self.identity.agent_id,
            self.execution.root_call_id or self.execution.call_id,
            server_id,
        )

    def require_connections(self) -> ToolConnections:
        """The bound connected accounts; raises when the tool declared no ``requires=``."""
        if self.connections is None:
            raise RuntimeError("runtime.connections is unbound: the tool declares no requires= connections")
        return self.connections


__all__ = ["AgentInvocationMode", "RuntimeContext"]
