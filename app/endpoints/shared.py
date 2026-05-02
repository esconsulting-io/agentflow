"""Shared components for agent endpoints."""

import asyncio
import json
from typing import Any, Literal, cast

from fastapi import HTTPException, status
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.schemas.knowledge_bases import RetrievalOptions

# Import framework components
from framework.agents.agent import Agent
from framework.agents.sub_agent import SubAgent
from framework.llm.model_registry import get_supported_model_ids, is_supported_model
from framework.logging.enhanced_logger import get_logger
from framework.prompts.block_registry import normalize_prompt_mode, normalize_prompt_tags, validate_prompt_block_name
from framework.prompts.configuration import normalize_prompt_block_ids, normalize_prompt_custom_instructions
from framework.utils.event_collection import collect_events_to_json  # noqa: F401 — re-exported for endpoint modules

logger = get_logger()

REQUEST_ID_LIST_MAX_ITEMS = 50
CONTEXT_REFS_MAX_ITEMS = 25
CONTEXT_REF_MAX_FIELDS = 8
CONTEXT_REF_FIELD_MAX_CHARS = 256
SESSION_CONTEXT_MAX_BYTES = 20_000
SESSION_CONTEXT_MAX_DEPTH = 6
SESSION_CONTEXT_MAX_ITEMS = 100
SESSION_CONTEXT_MAX_STRING_CHARS = 4_000
SESSION_CONTEXT_MAX_KEY_CHARS = 128


def compact_metadata_values(metadata: dict[str, Any]) -> dict[str, Any]:
    """Drop null and blank-string metadata values while preserving other values."""
    return {
        key: value
        for key, value in metadata.items()
        if value is not None and (not isinstance(value, str) or bool(value.strip()))
    }


def _validate_session_context_value(value: Any, *, depth: int = 0, path: str = "session_context") -> None:
    if depth > SESSION_CONTEXT_MAX_DEPTH:
        raise ValueError(f"'{path}' cannot be nested deeper than {SESSION_CONTEXT_MAX_DEPTH} levels")
    if isinstance(value, dict):
        if len(value) > SESSION_CONTEXT_MAX_ITEMS:
            raise ValueError(f"'{path}' cannot contain more than {SESSION_CONTEXT_MAX_ITEMS} keys")
        for raw_key, child in value.items():
            if not isinstance(raw_key, str):
                raise ValueError(f"'{path}' keys must be strings")
            key = raw_key.strip()
            if not key:
                raise ValueError(f"'{path}' cannot contain empty keys")
            if len(key) > SESSION_CONTEXT_MAX_KEY_CHARS:
                raise ValueError(f"'{path}' keys cannot exceed {SESSION_CONTEXT_MAX_KEY_CHARS} characters")
            _validate_session_context_value(child, depth=depth + 1, path=f"{path}.{key}")
        return
    if isinstance(value, list):
        if len(value) > SESSION_CONTEXT_MAX_ITEMS:
            raise ValueError(f"'{path}' cannot contain more than {SESSION_CONTEXT_MAX_ITEMS} items")
        for index, child in enumerate(value):
            _validate_session_context_value(child, depth=depth + 1, path=f"{path}[{index}]")
        return
    if isinstance(value, str):
        if len(value) > SESSION_CONTEXT_MAX_STRING_CHARS:
            raise ValueError(f"'{path}' strings cannot exceed {SESSION_CONTEXT_MAX_STRING_CHARS} characters")
        return
    if value is None or isinstance(value, (bool, int, float)):
        return
    raise ValueError(f"'{path}' values must be JSON primitives, objects, or arrays")


def _normalize_optional_id_list(v: list[str] | None, field_name: str) -> list[str] | None:
    if v is None:
        return None
    if len(v) > REQUEST_ID_LIST_MAX_ITEMS:
        raise ValueError(f"'{field_name}' cannot contain more than {REQUEST_ID_LIST_MAX_ITEMS} entries")
    normalized: list[str] = []
    for raw in v:
        if not isinstance(raw, str):
            raise ValueError(f"'{field_name}' entries must be strings")
        item = raw.strip()
        if not item:
            raise ValueError(f"'{field_name}' cannot contain empty values")
        if len(item) > CONTEXT_REF_FIELD_MAX_CHARS:
            raise ValueError(f"'{field_name}' entries cannot exceed {CONTEXT_REF_FIELD_MAX_CHARS} characters")
        normalized.append(item)
    return normalized


def _normalize_context_refs(v: list[dict[str, str]] | None) -> list[dict[str, str]] | None:
    if v is None:
        return None
    if len(v) > CONTEXT_REFS_MAX_ITEMS:
        raise ValueError(f"'context_refs' cannot contain more than {CONTEXT_REFS_MAX_ITEMS} entries")

    normalized: list[dict[str, str]] = []
    for index, ref in enumerate(v):
        if not isinstance(ref, dict):
            raise ValueError("'context_refs' entries must be objects")
        if len(ref) > CONTEXT_REF_MAX_FIELDS:
            raise ValueError(f"'context_refs[{index}]' cannot contain more than {CONTEXT_REF_MAX_FIELDS} fields")
        normalized_ref: dict[str, str] = {}
        for raw_key, raw_value in ref.items():
            if not isinstance(raw_key, str) or not isinstance(raw_value, str):
                raise ValueError("'context_refs' keys and values must be strings")
            key = raw_key.strip()
            value = raw_value.strip()
            if not key or not value:
                raise ValueError("'context_refs' keys and values cannot be empty")
            if len(key) > SESSION_CONTEXT_MAX_KEY_CHARS:
                raise ValueError(f"'context_refs' keys cannot exceed {SESSION_CONTEXT_MAX_KEY_CHARS} characters")
            if len(value) > CONTEXT_REF_FIELD_MAX_CHARS:
                raise ValueError(f"'context_refs' values cannot exceed {CONTEXT_REF_FIELD_MAX_CHARS} characters")
            normalized_ref[key] = value
        normalized.append(normalized_ref)
    return normalized


def _normalize_session_context(v: dict[str, Any] | None) -> dict[str, Any] | None:
    if v is None:
        return None
    _validate_session_context_value(v)
    try:
        encoded = json.dumps(v, ensure_ascii=False, separators=(",", ":"))
    except (TypeError, ValueError) as exc:
        raise ValueError("'session_context' must be JSON-serializable") from exc
    if len(encoded.encode("utf-8")) > SESSION_CONTEXT_MAX_BYTES:
        raise ValueError(f"'session_context' cannot exceed {SESSION_CONTEXT_MAX_BYTES} bytes")
    return v


# =============================================================================
# PYDANTIC MODELS
# =============================================================================


# -- Common response models --------------------------------------------------


class MessageResponse(BaseModel):
    """Response containing a simple message string."""

    message: str


class SuccessResponse(BaseModel):
    """Response confirming a boolean success status."""

    success: bool


class DeleteResponse(BaseModel):
    """Response confirming deletion of a resource by id."""

    deleted: bool
    id: str


# -- Domain models -----------------------------------------------------------


class ToolInfo(BaseModel):
    """Tool information response model."""

    id: str
    name: str
    label: str | None = None
    description: str | None = None
    parameters: dict[str, Any] = Field(default_factory=dict)
    group: str | None = None
    tags: list[str] = Field(default_factory=list)
    icon: str | None = None
    icon_type: str | None = None
    icon_url: str | None = None
    icon_display: str | None = None
    icon_variant: str | None = None
    icon_color: str | None = None
    animation_type: str | None = None
    source_type: str | None = None
    show_in_timeline: bool = True
    show_in_panel: bool = False
    examples: list[dict[str, Any]] = Field(default_factory=list)
    requires_approval: bool | None = None
    agent_id: str | None = None
    agent_name: str | None = None
    revision: int = 1
    version: int = 1
    updated_at: str | None = None


class MemoryPolicy(BaseModel):
    """Per-request memory retrieval and injection controls."""

    model_config = ConfigDict(extra="forbid")

    archival_mode: Literal["tool_only", "auto", "off"] = "tool_only"
    archival_limit: int = Field(default=10, ge=1, le=50)
    archival_min_score: float | None = Field(default=None, ge=0.0)
    include_user_core: bool = True
    include_agent_core: bool = True


async def recall_archival_for_memory_policy(
    *,
    memory_policy: MemoryPolicy | None,
    user_id: str,
    message: str | None,
    agent_id: str | None = None,
    timeout_sec: float | None = None,
    label: str = "archival_recall",
) -> list[str] | None:
    """Recall archival memory when the request policy opts into automatic recall.

    This is best-effort enrichment: failures and timeouts should not fail the
    user turn or prompt preview.
    """
    if not memory_policy or memory_policy.archival_mode != "auto":
        return None

    async def _recall() -> list[str] | None:
        from framework.memory.memory_service import recall_archival

        return (
            await recall_archival(
                user_id,
                message or "",
                agent_id=agent_id,
                limit=memory_policy.archival_limit,
                min_score=memory_policy.archival_min_score,
            )
            or None
        )

    try:
        if timeout_sec is None:
            return await _recall()
        return await asyncio.wait_for(_recall(), timeout=timeout_sec)
    except asyncio.TimeoutError:
        timeout_label = f"{timeout_sec:.1f}" if timeout_sec is not None else "unknown"
        logger.warning(f"Archival memory recall timed out after {timeout_label}s (non-fatal): {label}")
        return None
    except Exception as e:  # noqa: BLE001 — optional memory enrichment should not fail the request
        logger.warning(f"Archival memory recall failed (non-fatal): {e}")
        return None


class InlinePromptBlock(BaseModel):
    """Request-time prompt block body supplied by an SDK/client."""

    model_config = ConfigDict(extra="forbid")

    name: str
    description: str | None = None
    message: Literal["system", "user"] | None = None
    type: Literal["static"] = "static"
    mode: Literal["cached", "real_time"] | None = None
    scope: Literal["conversation", "turn"] | None = None
    tags: list[str] = Field(default_factory=list)
    order: int | None = None
    ttl: int | None = Field(default=None, ge=1, le=3600)
    body: str
    enabled: bool = True

    @field_validator("name")
    @classmethod
    def validate_name(cls, value: str) -> str:
        return validate_prompt_block_name(value)

    @field_validator("tags")
    @classmethod
    def validate_tags(cls, value: list[str]) -> list[str]:
        return normalize_prompt_tags(value)

    @field_validator("body")
    @classmethod
    def validate_body(cls, value: str) -> str:
        if not isinstance(value, str):
            raise ValueError("'body' must be a string")
        return value

    @model_validator(mode="after")
    def apply_prompt_block_defaults(self) -> "InlinePromptBlock":
        if self.scope is None:
            self.scope = "turn"
        if self.message is None:
            self.message = "user" if self.scope == "turn" else "system"
        self.mode = normalize_prompt_mode(self.mode, default="real_time" if self.scope == "turn" else "cached")
        return self


class BaseAgentRequest(BaseModel):
    """Clean request model with file attachment support."""

    # Hard-breaking: reject unknown fields at the API boundary.
    model_config = ConfigDict(protected_namespaces=(), extra="forbid")

    message: str
    conversation_id: str
    message_id: str
    call_id: str | None = None

    # Conversation origin columns. These are promoted out of the legacy
    # conversation metadata JSON so the UI can filter and back-link chats.
    source: str | None = None
    source_id: str | None = None
    source_metadata: dict[str, Any] | None = None

    # File attachments
    attachment_ids: list[str] | None = None  # List of file IDs from upload

    # Knowledge base integration
    knowledge_bases: list[str] | None = None  # List of knowledge base IDs to search
    retrieval_options: RetrievalOptions | None = None  # Optional per-run KB search tuning

    # Skills override (allowlist; narrows agent's effective skill catalog for this run)
    skills: list[str] | None = None

    # Artifacts override (allowlist; narrows agent's effective artifact catalog for this run)
    artifacts: list[str] | None = None

    # Memory context controls. Core memory is included by default; archival
    # memory is tool-only unless a caller explicitly opts into auto recall.
    memory_policy: MemoryPolicy | None = None

    # Request-time prompt context supplied by SDK/client. These persist as
    # hidden model input with the turn, separate from visible chat content.
    prompt_blocks: list[InlinePromptBlock] | None = None

    # Unified context references (CRM records, Slack channels/users, future sources)
    # Example: [{"system": "crm", "type": "account", "id": "001xxx"},
    #           {"system": "slack", "type": "public_channel", "id": "C0123..."}]
    context_refs: list[dict[str, str]] | None = None

    # Execution control
    stream: bool = True
    verbose: bool = False

    # Conversation-specific capability overrides. These default from user
    # settings when absent and are passed through to Agent._do().
    enable_planning: bool | None = None
    enable_reflection: bool | None = None

    # LLM overrides
    model: str | None = None
    temperature: float | None = None

    # Fine-grained generation overrides
    max_tokens: int | None = None
    top_p: float | None = Field(default=None, ge=0.0, le=1.0)
    frequency_penalty: float | None = None
    presence_penalty: float | None = None
    max_turns: int | None = None

    # Vision options
    image_detail: str | None = "auto"  # "low", "high", or "auto" for OpenAI vision API

    # Conversation-aware KB query rewriting (off by default — costs one
    # extra LLM call per KB search). When True and there's prior
    # conversation history, the rewriter resolves pronouns/ellipsis
    # against the last few turns before the vector search.
    enable_query_rewrite: bool = False

    # Reasoning parameters (for GPT-5, o1, etc.)
    reasoning_effort: str | None = None  # "none", "low", "medium", "high", "xhigh"
    reasoning_summary: str | None = None  # "auto", "concise", "detailed"

    # Tool selection (for UI-based tool filtering)
    selected_tools: list[str] | None = None  # List of enabled tool names/IDs

    # Client context
    client_timezone: str | None = None  # IANA timezone, e.g. "America/New_York"
    session_context: dict[str, Any] | None = None  # Namespaced client context (page, selection, etc.)

    @field_validator("message", "conversation_id", "message_id")
    @classmethod
    def validate_required_non_empty_strings(cls, v: str, info):
        """Reject empty/whitespace-only required string fields."""
        if not isinstance(v, str):
            raise ValueError(f"'{info.field_name}' must be a string")
        normalized = v.strip()
        if not normalized:
            raise ValueError(f"'{info.field_name}' cannot be empty")
        return normalized

    @field_validator("call_id")
    @classmethod
    def validate_optional_call_id(cls, v: str | None):
        if v is None:
            return None
        if not isinstance(v, str):
            raise ValueError("'call_id' must be a string")
        normalized = v.strip()
        if not normalized:
            raise ValueError("'call_id' cannot be empty")
        return normalized

    @field_validator("source", "source_id")
    @classmethod
    def validate_optional_origin_strings(cls, v: str | None, info):
        """Normalize optional origin identifiers while rejecting blanks."""
        if v is None:
            return None
        if not isinstance(v, str):
            raise ValueError(f"'{info.field_name}' must be a string")
        normalized = v.strip()
        if not normalized:
            raise ValueError(f"'{info.field_name}' cannot be empty")
        return normalized

    @field_validator("attachment_ids", "knowledge_bases", "selected_tools", "skills", "artifacts")
    @classmethod
    def validate_optional_id_lists(cls, v: list[str] | None, info):
        """Validate optional ID lists to avoid blank values crossing boundaries."""
        return _normalize_optional_id_list(v, info.field_name)

    @field_validator("context_refs")
    @classmethod
    def validate_context_refs(cls, v: list[dict[str, str]] | None):
        """Bound per-turn entity resolution fan-out and prompt-visible field sizes."""
        return _normalize_context_refs(v)

    @field_validator("prompt_blocks")
    @classmethod
    def validate_prompt_blocks(cls, v: list[InlinePromptBlock] | None):
        if v is not None and len(v) > 25:
            raise ValueError("'prompt_blocks' cannot contain more than 25 entries")
        return v

    @field_validator("session_context")
    @classmethod
    def validate_session_context(cls, v: dict[str, Any] | None):
        """Keep client-provided page/selection context bounded before prompt rendering."""
        return _normalize_session_context(v)

    @field_validator("model")
    @classmethod
    def validate_model(cls, v):
        """Validate that model is a supported model."""
        if v is not None and not is_supported_model(v):
            supported_models = get_supported_model_ids()
            raise ValueError(f"Unsupported model '{v}'. Supported models are: {', '.join(supported_models)}")
        return v

    @field_validator("image_detail")
    @classmethod
    def validate_image_detail(cls, v):
        """Validate that image_detail is a supported value."""
        if v is not None and v not in ["low", "high", "auto"]:
            raise ValueError(f"Unsupported image_detail '{v}'. Supported values are: 'low', 'high', 'auto'")
        return v


class ToolCallRequest(BaseModel):
    """Request model for calling tools directly."""

    model_config = ConfigDict(extra="forbid")

    arguments: dict[str, Any]
    conversation_id: str | None = None
    message_id: str | None = None
    idempotency_key: str | None = None
    stream: bool = True

    @field_validator("conversation_id", "message_id", "idempotency_key")
    @classmethod
    def validate_optional_ids(cls, v: str | None, info):
        """Reject empty/whitespace-only IDs while allowing direct one-shot calls."""
        if v is None:
            return None
        if not isinstance(v, str):
            raise ValueError(f"'{info.field_name}' must be a string")
        normalized = v.strip()
        if not normalized:
            raise ValueError(f"'{info.field_name}' cannot be empty")
        return normalized


class SubAgentCallRequest(BaseAgentRequest):
    """Request model for calling sub-agents directly."""

    # Hard-breaking: reject unknown fields like `additional_context`
    model_config = ConfigDict(protected_namespaces=(), extra="forbid")


class CapabilityRequest(BaseModel):
    """Request model for capability endpoints."""

    model_config = ConfigDict(extra="forbid")

    query: str
    call_id: str | None = None
    conversation_id: str | None = None
    knowledge_bases: list[str] | None = None
    limit: int = Field(default=5, ge=1, le=50)
    search_type: str = Field(default="hybrid", pattern="^(semantic|keyword|hybrid)$")

    # For reflection
    original_query: str | None = None
    response: str | None = None

    @field_validator("conversation_id")
    @classmethod
    def validate_optional_conversation_id(cls, v: str | None):
        if v is None:
            return None
        if not isinstance(v, str):
            raise ValueError("'conversation_id' must be a string")
        normalized = v.strip()
        if not normalized:
            raise ValueError("'conversation_id' cannot be empty")
        return normalized

    @field_validator("knowledge_bases")
    @classmethod
    def validate_knowledge_bases(cls, v: list[str] | None):
        return _normalize_optional_id_list(v, "knowledge_bases")


class ToolRegistrationRequest(BaseModel):
    """Request model for registering tools."""

    name: str
    description: str
    function_code: str  # Python code for the tool function
    parameters: dict[str, Any] = Field(default_factory=dict)
    tags: list[str] = Field(default_factory=list)
    group: str | None = None
    # UI/visual metadata
    icon: str | None = None
    icon_type: str | None = None
    icon_color: str | None = None
    icon_variant: str | None = None
    animation_type: str | None = None
    source_type: str | None = None
    show_in_timeline: bool = True
    show_in_panel: bool = False
    require_approval: bool = False
    # Schema/UX
    args_schema: dict[str, Any] | None = None
    param_descriptions: dict[str, str] | None = None
    # Security/runtime
    secure_execution: bool = True
    execution_timeout: float | None = None
    # Registration targets
    target_sub_agent_id: str | None = None
    target_agent_ids: list[str] | None = None
    # Optional LLM usage inside the tool
    llm_usage: dict[str, Any] | None = None
    # Optional client credentials toggles/config
    credentials: dict[str, Any] | None = None


class ToolUpdateRequest(BaseModel):
    """Request model for updating persistent user-created tools."""

    model_config = ConfigDict(extra="forbid")

    description: str | None = None
    function_code: str | None = None
    parameters: dict[str, Any] | None = None
    tags: list[str] | None = None
    group: str | None = None
    icon: str | None = None
    icon_type: str | None = None
    icon_color: str | None = None
    icon_variant: str | None = None
    animation_type: str | None = None
    args_schema: dict[str, Any] | None = None
    param_descriptions: dict[str, str] | None = None
    secure_execution: bool | None = None
    execution_timeout: float | None = None
    require_approval: bool | None = None
    llm_usage: dict[str, Any] | None = None
    credentials: dict[str, Any] | None = None
    expected_revision: int | None = Field(default=None, ge=1)


class ToolGenerationRequest(BaseModel):
    """Request model to generate tool function code via LLM."""

    model_config = {"protected_namespaces": ()}

    specification: str
    # Optional structured inputs definition from UI
    inputs: list[dict[str, Any]] | None = None  # [{name, type, required, description}]
    output_structure: dict[str, Any] | None = None
    system_prompt: str | None = None
    model: str | None = None
    temperature: float | None = None
    # Visual/behavior cues
    name: str | None = None
    description: str | None = None
    require_approval: bool = False
    icon: str | None = None
    tags: list[str] | None = None
    group: str | None = None
    # Authoring context
    attachment_ids: list[str] | None = None
    knowledge_bases: list[str] | None = None


class ToolDryRunRequest(BaseModel):
    """Request model to dry-run tool code in sandbox with mock/user inputs."""

    function_code: str
    arguments: dict[str, Any] = Field(default_factory=dict)
    # Optional hints
    args_schema: dict[str, Any] | None = None
    execution_timeout: float | None = None
    # Context
    attachment_ids: list[str] | None = None
    knowledge_bases: list[str] | None = None
    # Optional LLM usage in sandbox (Phase 2 for proxying; accepted now for forward-compat)
    llm_usage: dict[str, Any] | None = None


class ToolPersistenceRequest(BaseModel):
    """Request model to persist a tool as a decorated module for auto-discovery."""

    name: str
    description: str
    function_code: str
    tags: list[str] = Field(default_factory=list)
    group: str | None = None
    icon: str | None = None
    icon_color: str | None = None
    require_approval: bool = False
    module_name: str | None = None  # optional preferred filename (without .py)


class KnowledgeBaseSearchRequest(BaseModel):
    """Request model for KB search."""

    query: str
    limit: int = 10
    threshold: float = 0.0


class AgentConfigResponse(BaseModel):
    """Response model for agent configuration."""

    name: str
    description: str | None
    icon: str | None
    llm_config: dict[str, Any]
    system_prompt: str
    custom_instructions: str | None
    additional_context: dict[str, Any] | None
    max_turns: int
    enable_planning: bool
    enable_reflection: bool
    max_reflection_attempts: int
    knowledge_bases: list[str] | None
    tool_count: int
    sub_agent_count: int


class AgentConfigUpdate(BaseModel):
    """Request model for updating agent configuration."""

    model_config = ConfigDict(extra="forbid")

    description: str | None = None
    icon: str | None = None
    icon_type: str | None = None
    llm_config: dict[str, Any] | None = None
    system_prompt: str | None = None
    custom_instructions: str | None = None
    additional_context: dict[str, Any] | None = None
    max_turns: int | None = None
    enable_planning: bool | None = None
    enable_reflection: bool | None = None
    max_reflection_attempts: int | None = None
    knowledge_bases: list[str] | None = None


# =============================================================================
# PROMPT CONFIGURATION MODELS
# =============================================================================


class PromptConfigurationRequest(BaseModel):
    """Request model for saving prompt configuration."""

    block_ids: list[str]
    custom_instructions: str | None = None

    @field_validator("block_ids")
    @classmethod
    def normalize_block_ids(cls, value: list[str]) -> list[str]:
        return normalize_prompt_block_ids(value)

    @field_validator("custom_instructions")
    @classmethod
    def normalize_custom_instructions(cls, value: str | None) -> str | None:
        return normalize_prompt_custom_instructions(value)


class PromptConfigurationResponse(BaseModel):
    """Response model for prompt configuration."""

    agent_name: str
    block_ids: list[str]
    custom_instructions: str | None = None
    last_updated: str | None = None


class SystemPromptPreviewRequest(BaseModel):
    """Request model for previewing the full system prompt."""

    message: str | None = ""
    attachment_ids: list[str] | None = None
    knowledge_bases: list[str] | None = None
    context_refs: list[dict[str, str]] | None = None
    model: str | None = None
    image_detail: str | None = "auto"
    client_timezone: str | None = None
    session_context: dict[str, Any] | None = None
    memory_policy: MemoryPolicy | None = None
    prompt_blocks: list[InlinePromptBlock] | None = None

    @field_validator("attachment_ids", "knowledge_bases")
    @classmethod
    def validate_optional_id_lists(cls, v: list[str] | None, info):
        return _normalize_optional_id_list(v, info.field_name)

    @field_validator("context_refs")
    @classmethod
    def validate_context_refs(cls, v: list[dict[str, str]] | None):
        return _normalize_context_refs(v)

    @field_validator("prompt_blocks")
    @classmethod
    def validate_prompt_blocks(cls, v: list[InlinePromptBlock] | None):
        if v is not None and len(v) > 25:
            raise ValueError("'prompt_blocks' cannot contain more than 25 entries")
        return v

    @field_validator("session_context")
    @classmethod
    def validate_session_context(cls, v: dict[str, Any] | None):
        return _normalize_session_context(v)

    @field_validator("model")
    @classmethod
    def validate_model(cls, v):
        """Validate that model is a supported model."""
        if v is not None and not is_supported_model(v):
            supported_models = get_supported_model_ids()
            raise ValueError(f"Unsupported model '{v}'. Supported models are: {', '.join(supported_models)}")
        return v

    @field_validator("image_detail")
    @classmethod
    def validate_image_detail(cls, v):
        """Validate that image_detail is a supported value."""
        if v is not None and v not in ["low", "high", "auto"]:
            raise ValueError(f"Unsupported image_detail '{v}'. Supported values are: 'low', 'high', 'auto'")
        return v


class SystemPromptPreviewResponse(BaseModel):
    """Response model for the outbound LLM prompt preview."""

    system_prompt: str
    messages: list[dict[str, Any]]
    tokens_estimated: int


class PromptBlocksResponse(BaseModel):
    """Response model for listing prompt blocks."""

    blocks: list[dict[str, Any]]  # Will contain PromptBlockMetadata serialized
    agent_defaults: list[str]
    available_categories: list[str]


# =============================================================================
# HELPER FUNCTIONS
# =============================================================================

# Global reference to agent registry - will be set by main.py
_agent_registry = None


def set_agent_registry(registry):
    """Set the agent registry reference. Called by main.py during startup."""
    global _agent_registry
    _agent_registry = registry


def get_agent_registry():
    """Get the agent registry."""
    global _agent_registry

    if _agent_registry is not None:
        return _agent_registry

    # Agent registry must be set by calling set_agent_registry() during initialization
    raise RuntimeError(
        "Agent registry not initialized. set_agent_registry() must be called during application startup."
    )


async def get_agent_by_id(agent_id: str) -> Agent:
    """Get agent by ID or raise HTTPException."""
    if not isinstance(agent_id, str) or not agent_id.strip():
        raise HTTPException(status_code=400, detail="Agent ID is required")

    registry = get_agent_registry()

    normalized_agent_id = agent_id.strip()
    agent = await registry.get_agent_by_id(normalized_agent_id)
    if not agent:
        raise HTTPException(status_code=404, detail=f"Agent with ID '{normalized_agent_id}' not found")
    return agent


async def get_sub_agent_by_id(agent: Agent, subagent_id: str):
    """
    Get sub-agent by ID from parent agent, returning None if missing.

    Use this when the caller needs to branch on existence (e.g. "assign
    tool if the sub-agent exists"). For endpoints that must 404 on a
    missing sub-agent, use `require_sub_agent` instead.

    Args:
        agent: Parent agent instance
        subagent_id: Sub-agent ID (UUID) or name

    Returns:
        Sub-agent instance or None if not found
    """
    if not isinstance(subagent_id, str) or not subagent_id.strip():
        raise HTTPException(status_code=400, detail="Sub-agent ID is required")

    # Database-driven architecture: use async lazy loading
    return await agent.get_sub_agent(subagent_id.strip())


async def require_sub_agent(agent: Agent, subagent_id: str) -> SubAgent:
    """
    Get sub-agent by ID from parent agent, raising HTTP 404 if missing.

    Canonical helper for sub-agent endpoints that must fail with a
    consistent 404 response when the sub-agent cannot be resolved.

    Args:
        agent: Parent agent instance
        subagent_id: Sub-agent ID (UUID) or name

    Returns:
        Sub-agent instance.

    Raises:
        HTTPException(400) if `subagent_id` is empty/whitespace.
        HTTPException(404) if no sub-agent matches.
    """
    sub_agent = await get_sub_agent_by_id(agent, subagent_id)
    if sub_agent is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Sub-agent '{subagent_id}' not found",
        )
    return cast(SubAgent, sub_agent)


def config_to_dict(config_obj: object) -> dict:
    """Convert a config object to a plain dict, handling both dict and object types."""
    if isinstance(config_obj, dict):
        return config_obj
    if hasattr(config_obj, "__dict__"):
        return {k: v for k, v in config_obj.__dict__.items() if not k.startswith("_")}
    return {}
