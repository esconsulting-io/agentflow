"""
Database contracts and row models for AgentFlow.

PostgreSQL is the only in-repo database implementation. The interface below is
kept as a compatibility/type boundary for application code, not as an invitation
to add backend abstractions without a second concrete implementation.
"""

from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable, Collection, Sequence
from datetime import datetime
import os
from typing import TYPE_CHECKING, Annotated, Any, Literal, TypeAlias, TypedDict

from pydantic import BaseModel, Field

from framework.models.enums import ExecutionType

if TYPE_CHECKING:
    from sqlalchemy.orm import sessionmaker

    from framework.memory.recall import ArchivalMemoryMatch
    from framework.models.agent_models import AgentConfig


# asyncpg connect_args required behind pgbouncer in transaction pool mode:
# pgbouncer rebinds the server connection between transactions, so asyncpg's
# per-connection prepared-statement cache can land on a backend that has
# never seen the cached name (or has an unrelated one under the same name)
# and fail with 'prepared statement "__asyncpg_stmt_xxx" already exists'.
# Keep this constant importable for existing callers. Use
# asyncpg_pgbouncer_connect_args(...) when the caller needs to decide whether
# the deployment is actually behind pgbouncer.
ASYNCPG_PGBOUNCER_CONNECT_ARGS: dict[str, int] = {"statement_cache_size": 0}
_DB_PGBOUNCER_MODE: bool | None = None

# pgvector HNSW query-time candidate-list size (ef_search) for the memory
# recall/dedup vector probes. Higher = better recall, slower scan. Applied via
# ``SET LOCAL hnsw.ef_search`` inside an explicit transaction (it does not
# survive autocommit). The effective value is floored to at least the query's
# candidate count so the graph traversal never silently caps results below what
# the selective owner/scope/agent post-filter needs, and capped at
# ``HNSW_EF_SEARCH_MAX``. Reads the same ``PGVECTOR_HNSW_EF_SEARCH*`` env vars as
# the KB vector path so an operator tunes both index depths in one place.
HNSW_EF_SEARCH = int(os.getenv("PGVECTOR_HNSW_EF_SEARCH", "200"))
HNSW_EF_SEARCH_MAX = int(os.getenv("PGVECTOR_HNSW_EF_SEARCH_MAX", "1000"))


def parse_env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    value = raw.strip().lower()
    if value in {"1", "true", "t", "yes", "y", "on"}:
        return True
    if value in {"0", "false", "f", "no", "n", "off"}:
        return False
    raise ValueError(f"{name} must be a boolean value")


def db_pgbouncer_mode_enabled() -> bool:
    """Return whether this deployment uses pgbouncer transaction pooling."""
    global _DB_PGBOUNCER_MODE
    if _DB_PGBOUNCER_MODE is not None:
        return _DB_PGBOUNCER_MODE
    _DB_PGBOUNCER_MODE = parse_env_bool("DB_PGBOUNCER_MODE", False)
    return _DB_PGBOUNCER_MODE


def asyncpg_pgbouncer_connect_args(enabled: bool) -> dict[str, int]:
    """Return asyncpg connect args required only for pgbouncer mode."""
    if enabled:
        return dict(ASYNCPG_PGBOUNCER_CONNECT_ARGS)
    return {}


CONVERSATION_RUN_OPEN_STATUSES = ("queued", "running", "waiting_for_user")
CONVERSATION_RUN_TERMINAL_STATUSES = frozenset({"completed", "failed", "cancelled"})
CONVERSATION_RUN_STATUSES = frozenset((*CONVERSATION_RUN_OPEN_STATUSES, *CONVERSATION_RUN_TERMINAL_STATUSES))
ConversationRunStatus: TypeAlias = Literal["queued", "running", "waiting_for_user", "completed", "failed", "cancelled"]
CONVERSATION_STREAMING_TEXT_SIGNATURE_FIELD_SEPARATOR = "\x1e"
CONVERSATION_STREAMING_TEXT_SIGNATURE_ROW_SEPARATOR = "\x1f"
# Drives ``ConversationData.has_active_generation`` (list/timeline/metadata API): true when
# a root ``conversation_runs`` row is still in this agent-work phase. Excludes
# ``waiting_for_user`` (run blocked on the human — not “generating”; use markers such as
# ``needs_reply`` / ``needs_approval`` for inbox affordances). Do not derive this from
# ``conversation_markers`` (e.g. ``in_progress``) or from ``conversation_parts``.
CONVERSATION_RUN_IN_FLIGHT_AGENT_STATUSES = frozenset({"queued", "running"})
CONVERSATION_ATTENTION_PRIORITIES = ("needs_approval", "needs_reply", "needs_review")
CONVERSATION_ATTENTION_STATUSES = frozenset((*CONVERSATION_ATTENTION_PRIORITIES, "none"))
ConversationAttentionStatus: TypeAlias = Literal["needs_approval", "needs_reply", "needs_review", "none"]


class ConversationInboxCountsData(TypedDict):
    all: int
    read: int
    unread: int
    needs_approval: int
    needs_reply: int
    needs_review: int


SLACK_THREAD_ORIGIN_TYPE = "slack_thread"
AGENT_LAB_ORIGIN_TYPE = "agent_lab"
WORKFLOW_CHAT_ORIGIN_TYPE = "workflow_chat"
CONVERSATION_ORIGIN_TYPES = frozenset(
    {
        "user_chat",
        "embedded_chat",
        WORKFLOW_CHAT_ORIGIN_TYPE,
        "system_chat",
        "direct_tool_chat",
        "direct_sub_agent_chat",
        AGENT_LAB_ORIGIN_TYPE,
        SLACK_THREAD_ORIGIN_TYPE,
    }
)
ConversationOriginType: TypeAlias = Literal[
    "user_chat",
    "embedded_chat",
    "workflow_chat",
    "system_chat",
    "direct_tool_chat",
    "direct_sub_agent_chat",
    "agent_lab",
    "slack_thread",
]
# Origin types whose conversations are surfaced to a human in the chat UI and
# must therefore carry a human-readable title. ``workflow_chat`` belongs here:
# a workflow-node chat is openable and continuable by the delegated user.
# Excludes the headless kinds — ``system_chat`` (background jobs) and the raw
# API surfaces (``direct_tool_chat``, ``direct_sub_agent_chat``).
USER_VISIBLE_CHAT_ORIGIN_TYPES = frozenset(
    {
        "user_chat",
        "embedded_chat",
        WORKFLOW_CHAT_ORIGIN_TYPE,
    }
)


def split_conversation_origin_type_filter(value: str | None) -> tuple[str, ...]:
    if value is None:
        return ()
    return tuple(value.split(","))


def validate_conversation_origin_type_filter(value: str | None, field_name: str = "origin_type") -> tuple[str, ...]:
    origin_types = split_conversation_origin_type_filter(value)
    if value is None:
        return origin_types
    if not all(origin_types):
        raise ValueError(f"'{field_name}' cannot include empty origin types")
    if any(origin_type != origin_type.strip() for origin_type in origin_types):
        raise ValueError(f"'{field_name}' cannot include leading or trailing whitespace")
    unsupported = [origin_type for origin_type in origin_types if origin_type not in CONVERSATION_ORIGIN_TYPES]
    if unsupported:
        raise ValueError(f"Unsupported {field_name}: {', '.join(unsupported)}")
    return origin_types


CONVERSATION_GRANT_GRANTEE_TYPES = frozenset({"user", "tenant"})
ConversationGrantGranteeType: TypeAlias = Literal["user", "tenant"]
# ``owner`` is an access-check level and response value, not a shareable API
# grant level. Owner rows are lifecycle-owned by conversation creation.
CONVERSATION_GRANT_ACCESS_LEVELS = frozenset({"owner", "editor", "viewer"})
ConversationGrantAccessLevel: TypeAlias = Literal["owner", "editor", "viewer"]
CONVERSATION_GRANT_ACCESS_ORDER = {"viewer": 0, "editor": 1, "owner": 2}
CONVERSATION_TENANT_GRANTEE_ID = "*"
CONVERSATION_OWNER_GRANT_SOURCE = "owner"
CONVERSATION_DIRECT_SHARE_GRANT_SOURCE = "direct_share"
CONVERSATION_ORIGIN_TYPE_MAX_CHARS = 64
CONVERSATION_ORIGIN_ID_MAX_CHARS = 255
CONVERSATION_GRANT_GRANTEE_ID_MAX_CHARS = 255
CONVERSATION_GRANT_SOURCE_MAX_CHARS = 64

CONVERSATION_MARKER_KINDS = frozenset(CONVERSATION_ATTENTION_PRIORITIES)
ConversationMarkerKind: TypeAlias = Literal["needs_approval", "needs_reply", "needs_review"]
CONVERSATION_MARKER_STATES = frozenset({"active", "resolved"})
ConversationMarkerState: TypeAlias = Literal["active", "resolved"]
CONVERSATION_MARKER_SEVERITIES = frozenset({"info", "warning", "error"})
ConversationMarkerSeverity: TypeAlias = Literal["info", "warning", "error"]
CONVERSATION_MARKER_SOURCE_TYPES = frozenset({"approval_request", "question_request", "artifact", "goal"})
ConversationMarkerSourceType: TypeAlias = Literal["approval_request", "question_request", "artifact", "goal"]


JsonObjectBag: TypeAlias = Annotated[dict[str, Any], Field(strict=True)]
StrictIntValue: TypeAlias = Annotated[int, Field(strict=True)]
ArtifactStateSystemEventBuilder: TypeAlias = Callable[
    [Any, dict[str, Any]],
    Awaitable[Sequence[dict[str, Any]]] | Sequence[dict[str, Any]],
]
ArtifactSystemEventBuilder: TypeAlias = Callable[
    [Any],
    Awaitable[Sequence[dict[str, Any]]] | Sequence[dict[str, Any]],
]


class AttachmentLinkingError(ValueError):
    """Raised when a conversation part cannot atomically claim its attachments."""

    def __init__(self, attachment_ids: Sequence[str]):
        self.attachment_ids = tuple(attachment_ids)
        super().__init__("One or more attachments could not be linked to the message.")


def json_object_arg(value: dict[str, Any] | None, field_name: str) -> dict[str, Any]:
    """Return the JSON-object value for an optional service argument."""
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ValueError(f"{field_name} must be a JSON object")
    return value


def conversation_access_satisfies(access_level: str | None, required_access_level: str = "viewer") -> bool:
    """Return whether a grant level satisfies a requested conversation action."""
    if required_access_level not in CONVERSATION_GRANT_ACCESS_LEVELS:
        raise ValueError(f"Unsupported conversation access level: {required_access_level}")
    if access_level not in CONVERSATION_GRANT_ACCESS_LEVELS:
        return False
    return CONVERSATION_GRANT_ACCESS_ORDER[access_level] >= CONVERSATION_GRANT_ACCESS_ORDER[required_access_level]


def validate_conversation_grant_values(
    grantee_type: str,
    grantee_id: str,
    access_level: str,
    *,
    allow_owner_grant: bool = False,
) -> tuple[str, str, str]:
    """Validate the exact conversation grant tuple shared by API and DB paths."""
    if not isinstance(grantee_type, str) or not grantee_type:
        raise ValueError("Conversation grant grantee_type must be 'user' or 'tenant'")
    if not isinstance(grantee_id, str):
        raise ValueError("Conversation grant grantee_id is required")
    if not isinstance(access_level, str) or not access_level:
        raise ValueError("Conversation grant access_level must be 'owner', 'editor', or 'viewer'")
    if grantee_type != grantee_type.strip():
        raise ValueError("Conversation grant grantee_type cannot include leading or trailing whitespace")
    if grantee_id != grantee_id.strip():
        raise ValueError("Conversation grant grantee_id cannot include leading or trailing whitespace")
    if access_level != access_level.strip():
        raise ValueError("Conversation grant access_level cannot include leading or trailing whitespace")

    if grantee_type not in CONVERSATION_GRANT_GRANTEE_TYPES:
        raise ValueError("Conversation grant grantee_type must be 'user' or 'tenant'")
    if access_level not in CONVERSATION_GRANT_ACCESS_LEVELS:
        raise ValueError("Conversation grant access_level must be 'owner', 'editor', or 'viewer'")
    if access_level == "owner" and not allow_owner_grant:
        raise ValueError("Owner grants are reserved for the conversation owner")
    if grantee_type == "tenant":
        if access_level != "viewer":
            raise ValueError("Tenant-wide grants must be viewer access")
        if grantee_id != CONVERSATION_TENANT_GRANTEE_ID:
            raise ValueError("Tenant-wide grants must use grantee_id '*'")
        return grantee_type, grantee_id, access_level
    if not grantee_id:
        raise ValueError("Conversation grant grantee_id is required")
    if len(grantee_id) > CONVERSATION_GRANT_GRANTEE_ID_MAX_CHARS:
        raise ValueError(
            f"Conversation grant grantee_id cannot exceed {CONVERSATION_GRANT_GRANTEE_ID_MAX_CHARS} characters"
        )
    return grantee_type, grantee_id, access_level


def validate_conversation_grant_source(grant_source: str | None) -> str | None:
    """Validate optional grant source labels before DB writes."""
    if grant_source is None:
        return None
    if not isinstance(grant_source, str):
        raise ValueError("Conversation grant_source must be a string")
    if not grant_source:
        raise ValueError("Conversation grant_source cannot be empty")
    if grant_source != grant_source.strip():
        raise ValueError("Conversation grant_source cannot include leading or trailing whitespace")
    if len(grant_source) > CONVERSATION_GRANT_SOURCE_MAX_CHARS:
        raise ValueError(f"Conversation grant_source cannot exceed {CONVERSATION_GRANT_SOURCE_MAX_CHARS} characters")
    return grant_source


def with_pgbouncer_dialect_args(url: str, enabled: bool = True) -> str:
    """Append SQLAlchemy's asyncpg-dialect prepared-statement cache disable to a URL.

    SQLAlchemy maintains its own prepared-statement cache (default 100) on
    top of asyncpg's; both must be disabled for pgbouncer transaction-pool
    mode. The dialect reads ``prepared_statement_cache_size`` from the URL
    query string at ``create_connect_args`` time — passing it as a
    ``create_async_engine(...)`` kwarg gets silently absorbed by ``**kwargs``
    in the dialect ctor and has no effect, so the URL is the safe channel.
    """
    if not enabled:
        return url
    sep = "&" if "?" in url else "?"
    return f"{url}{sep}prepared_statement_cache_size=0"


class DatabaseConfig(BaseModel):
    """Configuration for database connections."""

    database_type: str  # Currently "postgresql"; other values are rejected by connection.create_database_instance.
    connection_string: str
    pool_size: int = 5
    max_overflow: int = 0
    pool_timeout: int = 30
    pool_recycle: int = 3600
    pool_pre_ping: bool = True
    pool_use_lifo: bool = True
    echo: bool = False  # SQLAlchemy echo for debugging
    pgbouncer_mode: bool = False


class ConversationData(BaseModel):
    """Data structure for conversation records."""

    id: str
    owner_user_id: str | None = None  # Auth0 user ID string
    title: str | None = None
    agent_id: str | None = None
    metadata: JsonObjectBag = Field(default_factory=dict)
    origin_type: ConversationOriginType | None = None
    origin_id: str | None = None
    origin_metadata: dict[str, Any] | None = None
    last_read_at: datetime | None = None
    # Bumped only by user-visible parts (see ``is_user_visible_part``). The
    # SPA's unread-dot compares ``last_read_at`` against this — not
    # ``updated_at`` — so background tool/system/sub-agent activity does not
    # re-flag a chat the user has already read.
    last_message_at: datetime | None = None
    created_at: datetime
    updated_at: datetime
    is_active: bool = True
    replay_version: int = 0
    append_seq: int = 0
    structural_version: int = 0
    has_active_generation: bool = False
    message_count: int | None = None
    attention_status: ConversationAttentionStatus | None = None
    access_level: ConversationGrantAccessLevel | None = None
    access_grants: list["ConversationGrantData"] = Field(default_factory=list)
    context_refs: list["ConversationContextRefData"] = Field(default_factory=list)


class ConversationGrantData(BaseModel):
    """A generic access grant for a conversation."""

    id: str | None = None
    conversation_id: str
    grantee_type: ConversationGrantGranteeType
    grantee_id: str
    access_level: ConversationGrantAccessLevel
    grant_source: str | None = None
    granted_by_user_id: str | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None
    revoked_at: datetime | None = None


class ConversationContextRefData(BaseModel):
    """A generic external object reference associated with a conversation."""

    id: str | None = None
    conversation_id: str
    ref_system: str
    ref_type: str
    ref_id: str
    relationship: str = "related"
    label: str | None = None
    metadata: JsonObjectBag = Field(default_factory=dict)
    created_at: datetime | None = None
    updated_at: datetime | None = None


def dedupe_conversation_context_refs(
    refs: Sequence[ConversationContextRefData] | None,
) -> list[ConversationContextRefData]:
    """Merge duplicate refs by their DB uniqueness key, preserving useful metadata."""
    deduped: dict[tuple[str, str, str, str], ConversationContextRefData] = {}
    for ref in refs or ():
        relationship = ref.relationship
        metadata = dict(json_object_arg(getattr(ref, "metadata", None), "Conversation context ref metadata"))
        ref_key = (ref.ref_system, ref.ref_type, ref.ref_id, relationship)
        existing = deduped.get(ref_key)
        if existing is None:
            deduped[ref_key] = ref.model_copy(update={"relationship": relationship, "metadata": metadata})
            continue
        merged_metadata = dict(
            json_object_arg(
                getattr(existing, "metadata", None),
                "Conversation context ref metadata",
            )
        )
        if metadata:
            merged_metadata = {**merged_metadata, **metadata}
        updates: dict[str, Any] = {"metadata": merged_metadata}
        if not existing.id and ref.id:
            updates["id"] = ref.id
        if not existing.label and ref.label:
            updates["label"] = ref.label
        deduped[ref_key] = existing.model_copy(update=updates)
    return list(deduped.values())


class ConversationRecallMatch(BaseModel):
    """One FTS-ranked conversation + its anchor seq for window reconstruction.

    Returned by ``PostgreSQLDatabase.search_conversations_for_recall`` and
    consumed by ``tools/conversations/search_past_conversations.py``. The
    ``anchor_seq`` is the ``conversation_parts.seq`` of the highest-scoring
    part within the conversation — the tool reconstructs a ±5 message window
    around that anchor for the agent.
    """

    conversation: ConversationData
    anchor_seq: int
    score: float


class ConversationRunData(BaseModel):
    """Data structure for root conversation execution lifecycle rows."""

    id: str
    conversation_id: str
    message_id: str | None = None
    root_call_id: str | None = None
    user_id: str | None = None
    status: ConversationRunStatus = "running"
    started_at: datetime
    updated_at: datetime
    completed_at: datetime | None = None
    error_info: dict[str, Any] | None = None
    metadata: JsonObjectBag = Field(default_factory=dict)


class ConversationMarkerData(BaseModel):
    """Data structure for user/system-facing conversation markers.

    Markers are the filterable inbox/action layer for work requiring user
    attention. Durable run lifecycle state lives in ``conversation_runs`` and
    per-user read cursors live in ``conversation_user_state``.
    """

    id: str
    conversation_id: str
    user_id: str | None = None
    kind: ConversationMarkerKind
    state: ConversationMarkerState = "active"
    source_type: ConversationMarkerSourceType | None = None
    source_id: str | None = None
    severity: ConversationMarkerSeverity | None = None
    value: JsonObjectBag = Field(default_factory=dict)
    created_at: datetime
    updated_at: datetime
    resolved_at: datetime | None = None


AGENT_TEXT_PART_TYPE = "agent_text"
AGENT_REASONING_PART_TYPE = "agent_reasoning"
AGENT_TRANSCRIPT_PART_TYPES = {AGENT_TEXT_PART_TYPE, AGENT_REASONING_PART_TYPE}
SYSTEM_EVENT_PART_TYPE = "system_event"
SYSTEM_EVENT_PART_TYPES = frozenset({SYSTEM_EVENT_PART_TYPE})
TRACE_PHASE_REQUEST_PART_TYPE = "phase_request"
TRACE_PHASE_RESPONSE_PART_TYPE = "phase_response"
TRACE_PHASE_PART_TYPES = frozenset({TRACE_PHASE_REQUEST_PART_TYPE, TRACE_PHASE_RESPONSE_PART_TYPE})
CONVERSATION_PART_TYPES = frozenset(
    {
        "user",
        AGENT_TEXT_PART_TYPE,
        AGENT_REASONING_PART_TYPE,
        "tool_request",
        "tool_response",
        "sub_agent_request",
        "sub_agent_response",
        TRACE_PHASE_REQUEST_PART_TYPE,
        TRACE_PHASE_RESPONSE_PART_TYPE,
        SYSTEM_EVENT_PART_TYPE,
    }
)
ConversationPartType: TypeAlias = Literal[
    "user",
    "agent_text",
    "agent_reasoning",
    "tool_request",
    "tool_response",
    "sub_agent_request",
    "sub_agent_response",
    "phase_request",
    "phase_response",
    "system_event",
]
CONVERSATION_PART_STATUSES = frozenset(
    {
        "queued",
        "running",
        "streaming",
        "completed",
        "failed",
        "cancelled",
        "failed_partial",
        "cancelled_partial",
    }
)
ConversationPartStatus: TypeAlias = Literal[
    "queued",
    "running",
    "streaming",
    "completed",
    "failed",
    "cancelled",
    "failed_partial",
    "cancelled_partial",
]
ConversationPartFeedback: TypeAlias = Literal["thumbs_up", "thumbs_down"]


class ConversationPartData(BaseModel):
    """Data structure for conversation part records.

    Unified model for all conversation elements: user messages, agent text
    segments, and execution request/response rows.
    """

    id: str
    conversation_id: str
    part_type: ConversationPartType
    seq: StrictIntValue

    content: str | None = None
    enrichment_data: dict[str, Any] | None = None

    call_id: str | None = None
    parent_call_id: str | None = None
    root_call_id: str | None = None

    tool_name: str | None = None
    input_data: dict[str, Any] | None = None
    output_data: dict[str, Any] | None = None
    error_info: dict[str, Any] | None = None
    # Execution rows use queued/running/completed/failed/cancelled. Agent text
    # rows may also use streaming/failed_partial/cancelled_partial while a
    # streamed assistant response is being durably checkpointed.
    status: ConversationPartStatus | None = None

    started_at: datetime | None = None
    completed_at: datetime | None = None
    duration_ms: StrictIntValue | None = None

    # Soft-replace marker set when a regenerate supersedes this part's turn.
    # ``None`` means the part is part of the active conversation view.
    replaced_at: datetime | None = None

    display_metadata: JsonObjectBag = Field(default_factory=dict)
    extra_metadata: JsonObjectBag = Field(default_factory=dict)
    feedback: ConversationPartFeedback | None = None
    feedback_updated_at: datetime | None = None

    # Reflection (self-critique) outcomes on the final assistant text row.
    # ``None`` on rows reflection never ran for; set on the accepted/forced
    # final turn so the flagged-inadequate set is queryable without a JSON scan.
    reflection_forced_final: bool | None = None
    reflection_rejected_count: StrictIntValue | None = None


EXECUTION_RESPONSE_PART_TYPES = {"tool_response", "sub_agent_response"}
EXECUTION_REQUEST_TO_RESPONSE_PART_TYPE = {
    "tool_request": "tool_response",
    "sub_agent_request": "sub_agent_response",
}
EXECUTION_REQUEST_PART_TYPES = set(EXECUTION_REQUEST_TO_RESPONSE_PART_TYPE)


def is_execution_request_part_type(part_type: str | None) -> bool:
    return part_type is not None and part_type in EXECUTION_REQUEST_PART_TYPES


def is_execution_response_part_type(part_type: str | None) -> bool:
    return part_type is not None and part_type in EXECUTION_RESPONSE_PART_TYPES


def is_trace_phase_request_part_type(part_type: str | None) -> bool:
    return part_type == TRACE_PHASE_REQUEST_PART_TYPE


def is_trace_phase_response_part_type(part_type: str | None) -> bool:
    return part_type == TRACE_PHASE_RESPONSE_PART_TYPE


def response_part_type_for_request(part_type: str) -> str:
    response_part_type = EXECUTION_REQUEST_TO_RESPONSE_PART_TYPE.get(part_type)
    if response_part_type is None:
        raise ValueError(f"Unsupported execution request part type: {part_type}")
    return response_part_type


USER_VISIBLE_PART_TYPES = frozenset({"user", AGENT_TEXT_PART_TYPE})
VISIBILITY_SUPPRESSING_FLAGS = ("ui_hidden", "hidden", "injected")
VISIBILITY_TRUTHY_STRING_FLAG_VALUES = ("true", "1", "yes")
_TRUTHY_STRING_FLAG_VALUES = frozenset(VISIBILITY_TRUTHY_STRING_FLAG_VALUES)


def is_user_visible_part(
    part_type: str | None,
    *,
    parent_call_id: str | None,
    extra_metadata: dict[str, Any] | None,
) -> bool:
    """Whether a conversation part should bump ``conversations.last_message_at``.

    User-visible = surfaces directly to the human reader: the user's own
    message, or the agent's top-level final-text reply. Sub-agent scopes,
    tool requests/responses, reasoning, and system events are excluded — they
    bump ``updated_at`` (for sidebar sort + change detection) but not the
    unread-dot comparator. Parts explicitly flagged ``ui_hidden`` / ``hidden``
    / ``injected`` in their extra_metadata are also excluded so a hidden
    follow-up or a parent-injected sub-agent prompt does not re-flag a read
    conversation. Suppression-flag values are decoded across the producer
    matrix — Python ``True``, JSON ``true``, string-coerced ``"True"`` /
    ``"TRUE"`` / ``"1"`` / ``"yes"``, and int ``1`` all suppress; a narrow
    ``is True`` check would let the upper-case / int variants slip through.
    """
    if part_type not in USER_VISIBLE_PART_TYPES:
        return False
    if parent_call_id is not None:
        return False
    if extra_metadata:
        for key in VISIBILITY_SUPPRESSING_FLAGS:
            value = extra_metadata.get(key)
            if (
                value is True
                or value == 1
                or (isinstance(value, str) and value.strip().lower() in _TRUTHY_STRING_FLAG_VALUES)
            ):
                return False
    return True


class ExecutionMetricData(BaseModel):
    """Data structure for execution metrics."""

    id: str
    call_id: str
    conversation_id: str | None  # Null once the owning conversation is deleted; the audit row survives.
    execution_type: ExecutionType
    total_tokens: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    total_cost: float = 0.0
    llm_calls: int = 0
    models_used: list[str] = []
    duration_ms: int | None = None
    success: bool = True
    error_type: str | None = None
    error_message: str | None = None
    custom_metrics: dict[str, Any] | None = None
    timestamp: datetime


class AttachmentData(BaseModel):
    """Data structure for attachment records."""

    id: str
    conversation_id: str | None = None  # Nullable for universal uploads
    part_id: str | None = None  # Nullable - attachments uploaded before the user part exists
    filename: str
    file_type: str
    file_size: int
    content_type: str | None = None
    file_path: str
    metadata: dict[str, Any] | None = None
    uploaded_at: datetime


# AgentData is now replaced by AgentConfig from framework.models.agent_models
# This provides a single source of truth for agent configuration and persistence


class UserSettingsData(BaseModel):
    """Data structure for user settings records.

    In database-per-tenant architecture, user_id is the Auth0 user ID string.
    """

    id: str
    user_id: str  # Auth0 user ID string
    settings: dict[str, Any]
    created_at: datetime
    updated_at: datetime


class PromptConfigData(BaseModel):
    """Data structure for persisted prompt assembly config."""

    id: str
    agent_id: str
    user_id: str | None = None
    static_block_ids: list[str]
    dynamic_block_ids: list[str]
    custom_instructions: str | None = None
    created_by_user_id: str | None = None
    created_at: datetime
    updated_at: datetime


class PromptBlockData(BaseModel):
    """Data structure for DB-backed prompt block rows."""

    id: str
    name: str
    description: str = ""
    message: str = "system"
    type: str = "static"
    mode: str = "cached"
    scope: str = "conversation"
    tags: list[str] = Field(default_factory=list)
    order: int | None = None
    ttl: int | None = None
    agents: list[str] = Field(default_factory=list)
    body: str | None = None
    previous: dict[str, Any] | None = None
    enabled: bool = True
    created_by_user_id: str | None = None
    created_at: datetime
    updated_at: datetime


class MemoryData(BaseModel):
    """Data structure for a user-owned memory row."""

    id: str
    owner_user_id: str
    scope: Literal["user", "agent"]
    agent_id: str | None = None
    kind: Literal["core", "archival"]
    content: str
    created_at: datetime
    updated_at: datetime
    deleted_at: datetime | None = None


class MemoryMutationData(BaseModel):
    """Validated memory write operation for database batch application."""

    action: Literal["add", "update", "delete"]
    id: str | None = None
    scope: Literal["user", "agent"] = "user"
    agent_id: str | None = None
    kind: Literal["core", "archival"] | None = None
    content: str | None = None
    # Final-state archival embedding (None for core rows, which are never
    # searched, and for deletes). Populated by the memory service before the
    # write so the row and its vector land in one transaction.
    content_embedding: list[float] | None = None
    # True when this ``update`` is a write-time dedup redirect of an archival
    # ``add`` onto a near-duplicate row probed in a separate session. If that
    # target was soft-deleted between probe and write, the batch reverts this
    # mutation to an insert of the original add rather than aborting — the add's
    # scope/agent/kind/content/embedding are all carried on this row.
    dedup_redirect: bool = False


class WikiPageData(BaseModel):
    """Full user-owned wiki page content."""

    owner_user_id: str
    path: str
    content: str
    created_at: datetime
    updated_at: datetime


class WikiPageSummaryData(BaseModel):
    """Lightweight wiki page metadata used for prompt maps and listings."""

    owner_user_id: str
    path: str
    size_chars: int
    created_at: datetime
    updated_at: datetime


class WikiDirectorySummaryData(BaseModel):
    """Top-level wiki directory metadata used for compact prompt maps."""

    name: str
    page_count: int


class WikiTreeEntryData(BaseModel):
    """Immediate child directory or page in the user-owned wiki tree."""

    kind: str
    path: str
    page_count: int | None = None
    size_chars: int | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None


class ArtifactData(BaseModel):
    """Data structure for artifact records.

    Artifacts are first-class, backend-managed entities representing interactive
    UI components (email drafts, meeting schedulers, etc.) with structured content
    and user interaction state.
    """

    id: str
    conversation_id: str
    artifact_type: str  # e.g., "draft_email", "draft_meeting_invite"
    content: dict[str, Any]  # Structured artifact data
    state: dict[str, Any] = Field(default_factory=dict)  # User interaction state (sent, cancelled, etc.)
    created_by_part_id: str | None = None
    updated_by_part_id: str | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None


class DatabaseInterface(ABC):
    """Compatibility interface for tenant-scoped database operations.

    ``PostgreSQLDatabase`` is the only implementation in this repo. Keep this
    boundary stable for existing type hints and imports; avoid expanding it as a
    generic multi-backend layer unless another implementation actually exists.
    """

    def __init__(self, config: DatabaseConfig):
        self.config = config

    @property
    @abstractmethod
    def async_session_factory(self) -> "sessionmaker":
        """Return the SQLAlchemy async session factory bound to this backend."""

    @abstractmethod
    async def initialize(self) -> None:
        """Initialize the database connection and schema."""
        pass

    @abstractmethod
    async def close(self) -> None:
        """Close the database connection."""
        pass

    @abstractmethod
    async def health_check(self) -> bool:
        """Check if the database is healthy and reachable."""
        pass

    # Conversation operations
    @abstractmethod
    async def create_conversation(self, conversation: ConversationData) -> ConversationData:
        """Create a new conversation."""
        pass

    @abstractmethod
    async def get_conversation(self, conversation_id: str, user_id: str | None = None) -> ConversationData | None:
        """Get a conversation by ID."""
        pass

    @abstractmethod
    async def find_conversation_by_origin(
        self,
        *,
        owner_user_id: str,
        origin_type: str,
        origin_id: str,
    ) -> ConversationData | None:
        """Return the conversation matching ``(owner_user_id, origin_type, origin_id)`` if any."""
        pass

    @abstractmethod
    async def update_conversation(self, conversation_id: str, updates: dict[str, Any]) -> ConversationData | None:
        """Update a conversation."""
        pass

    @abstractmethod
    async def list_conversations(
        self,
        user_id: str | None = None,
        limit: int = 50,
        offset: int = 0,
        agent_id: str | None = None,
        origin_type: str | None = None,
        metadata_key: str | None = None,
        metadata_contains: dict[str, Any] | None = None,
        context_ref_filter: dict[str, str] | None = None,
        exclude_origin_type: str | None = None,
        attention_status: str | None = None,
        attention_user_id: str | None = None,
        access_level: str | None = None,
        unread: bool | None = None,
        viewer_user_id: str | None = None,
    ) -> list[ConversationData]:
        """List conversations with pagination, optionally filtered by user."""
        pass

    @abstractmethod
    async def count_conversations(
        self,
        user_id: str | None = None,
        agent_id: str | None = None,
        origin_type: str | None = None,
        metadata_key: str | None = None,
        metadata_contains: dict[str, Any] | None = None,
        context_ref_filter: dict[str, str] | None = None,
        exclude_origin_type: str | None = None,
        attention_status: str | None = None,
        attention_user_id: str | None = None,
        access_level: str | None = None,
        unread: bool | None = None,
        viewer_user_id: str | None = None,
    ) -> int:
        """Count conversations matching the same filters as list_conversations."""
        pass

    @abstractmethod
    async def count_conversation_inbox(
        self,
        user_id: str | None = None,
        agent_id: str | None = None,
        origin_type: str | None = None,
        context_ref_filter: dict[str, str] | None = None,
        exclude_origin_type: str | None = None,
        attention_user_id: str | None = None,
        access_level: str | None = None,
        unread: bool | None = None,
        viewer_user_id: str | None = None,
        allow_tenant_scope: bool = False,
    ) -> ConversationInboxCountsData:
        """Count conversation inbox buckets in one consistent query."""
        pass

    @abstractmethod
    async def conversation_attention_statuses(
        self,
        conversation_ids: Sequence[str],
        *,
        user_id: str | None = None,
    ) -> dict[str, str]:
        """Return priority attention statuses for conversations."""
        pass

    @abstractmethod
    async def merge_conversation_metadata(self, conversation_id: str, metadata_delta: dict[str, Any]) -> None:
        """Atomically merge metadata_delta into a conversation's metadata."""
        pass

    @abstractmethod
    async def set_scoped_conversation_metadata(
        self,
        conversation_id: str,
        collection_key: str,
        scope_key: str,
        value: dict[str, Any],
    ) -> None:
        """Atomically set metadata[collection_key][scope_key] on a conversation."""
        pass

    @abstractmethod
    async def clear_scoped_conversation_metadata(
        self,
        conversation_id: str,
        collection_key: str,
        scope_key: str,
    ) -> None:
        """Atomically remove metadata[collection_key][scope_key] from a conversation."""
        pass

    @abstractmethod
    async def compare_and_set_memory_checkpoint(
        self,
        conversation_id: str,
        checkpoint: dict[str, Any],
        expected_updated_at: str | None,
    ) -> bool:
        """Atomically compare-and-set the llm_memory_checkpoint inside conversation metadata.

        Returns True if the checkpoint was written, False if the compare
        condition failed (a concurrent writer already advanced the checkpoint).
        """
        pass

    @abstractmethod
    async def compare_and_set_scoped_memory_checkpoint(
        self,
        conversation_id: str,
        scope_key: str,
        checkpoint: dict[str, Any],
        expected_updated_at: str | None,
    ) -> bool:
        """Atomically compare-and-set one scoped memory checkpoint.

        Returns True if the checkpoint was written, False if the compare
        condition failed (a concurrent writer already advanced that scoped
        checkpoint).
        """
        pass

    @abstractmethod
    async def delete_conversation(self, conversation_id: str) -> bool:
        """Delete a conversation and all related data."""
        pass

    @abstractmethod
    async def list_conversation_grants(self, conversation_id: str) -> list[ConversationGrantData]:
        """List active access grants for a conversation."""
        pass

    @abstractmethod
    async def upsert_conversation_grant(self, grant: ConversationGrantData) -> ConversationGrantData:
        """Create or update an active access grant for a conversation grantee."""
        pass

    @abstractmethod
    async def replace_conversation_context_refs(
        self,
        conversation_id: str,
        refs: Sequence[ConversationContextRefData],
    ) -> list[ConversationContextRefData]:
        """Replace a conversation's context references with the provided exact set."""
        pass

    @abstractmethod
    async def revoke_conversation_grant(self, conversation_id: str, grant_id: str) -> bool:
        """Soft-revoke an active conversation access grant."""
        pass

    @abstractmethod
    async def reserve_conversation_part_seq_block(
        self,
        conversation_id: str,
        block_size: int,
        *,
        session: Any | None = None,
    ) -> int:
        """Atomically reserve a contiguous seq block and return its starting seq."""
        pass

    # Conversation run operations
    @abstractmethod
    async def create_conversation_run(self, run: ConversationRunData) -> ConversationRunData:
        """Create a durable conversation execution lifecycle row."""
        pass

    @abstractmethod
    async def get_conversation_run(self, run_id: str) -> ConversationRunData | None:
        """Get a conversation run by ID."""
        pass

    @abstractmethod
    async def update_conversation_run(self, run_id: str, updates: dict[str, Any]) -> ConversationRunData | None:
        """Update a conversation run."""
        pass

    @abstractmethod
    async def list_conversation_runs(
        self,
        conversation_id: str,
        *,
        status: str | None = None,
        statuses: Sequence[str] | None = None,
        message_id: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[ConversationRunData]:
        """List runs for a conversation, newest first."""
        pass

    @abstractmethod
    async def count_conversation_runs(
        self,
        conversation_id: str,
        *,
        status: str | None = None,
    ) -> int:
        """Count runs for a conversation."""
        pass

    @abstractmethod
    async def list_all_conversation_runs(
        self,
        *,
        status: str | None = None,
        since: datetime | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[ConversationRunData]:
        """List runs across tenant conversations, newest first."""
        pass

    @abstractmethod
    async def count_all_conversation_runs(
        self,
        *,
        status: str | None = None,
        since: datetime | None = None,
    ) -> int:
        """Count runs across tenant conversations."""
        pass

    @abstractmethod
    async def get_conversation_run_by_root_call_id(self, root_call_id: str) -> ConversationRunData | None:
        """Lookup a conversation run by its ``root_call_id``.

        Used by the cancellation endpoint to resolve which conversation owns a
        cancelled call when no parts have been persisted yet (e.g. user
        cancels before the first ``agent_text`` row lands).
        """
        pass

    # Conversation marker operations
    @abstractmethod
    async def create_conversation_marker(self, marker: ConversationMarkerData) -> ConversationMarkerData:
        """Create a conversation marker."""
        pass

    @abstractmethod
    async def get_conversation_marker(self, marker_id: str) -> ConversationMarkerData | None:
        """Get a conversation marker by ID."""
        pass

    @abstractmethod
    async def update_conversation_marker(
        self,
        marker_id: str,
        updates: dict[str, Any],
    ) -> ConversationMarkerData | None:
        """Update a conversation marker."""
        pass

    @abstractmethod
    async def resolve_conversation_marker(self, marker_id: str) -> ConversationMarkerData | None:
        """Resolve a conversation marker."""
        pass

    @abstractmethod
    async def resolve_artifact_review_markers(self, artifact_type: str) -> int:
        """Resolve active artifact review markers for the given artifact type."""
        pass

    @abstractmethod
    async def list_conversation_markers(
        self,
        conversation_id: str,
        *,
        user_id: str | None = None,
        kind: str | None = None,
        state: str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> list[ConversationMarkerData]:
        """List markers for a conversation."""
        pass

    # Conversation parts operations
    @abstractmethod
    async def create_conversation_part(
        self,
        part: ConversationPartData,
        *,
        session: Any | None = None,
    ) -> ConversationPartData:
        """Create a new conversation part record."""
        pass

    @abstractmethod
    async def create_conversation_part_with_attachments(
        self,
        part: ConversationPartData,
        attachment_ids: Sequence[str],
    ) -> ConversationPartData:
        """Create a conversation part and link attachments in the same transaction."""
        pass

    @abstractmethod
    async def update_conversation_part(
        self,
        part_id: str,
        updates: dict[str, Any],
        *,
        bump_conversation_activity: bool = False,
        bump_replay_version: bool = True,
        session: Any | None = None,
    ) -> ConversationPartData | None:
        """Update an existing conversation part record.

        ``bump_conversation_activity`` refreshes the parent conversation's
        activity/replay metadata. For visible root messages this also bumps
        ``last_message_at`` for unread calculations.

        Trace-phase payload blobs are sidecar-managed and are not updated
        through this lightweight row update path. Writers that need to attach
        or replace ``input_data``/``output_data``/``error_info`` for phase rows
        must call ``upsert_trace_phase_payloads`` in the same transaction.
        """
        pass

    @abstractmethod
    async def complete_execution_part_atomic(
        self,
        *,
        request_part_id: str,
        response_part_id: str,
        request_updates: dict[str, Any],
        response_updates: dict[str, Any],
        session: Any | None = None,
    ) -> "ConversationPartData | None":
        """Finalize an execution request and persist its terminal response in one transaction.

        Reads the existing request row, applies ``request_updates`` to it,
        and either updates the existing response row (if one already exists
        for ``response_part_id``) with ``response_updates`` or inserts a
        fresh response row derived from the request row. All operations
        commit together so a connection drop can never leave the request
        marked completed without a matching response.
        Returns the response part on success, or None if the request row
        is missing.
        """
        pass

    @abstractmethod
    async def upsert_trace_phase_payloads(
        self,
        payloads: Sequence[Any],
        *,
        session: Any | None = None,
    ) -> None:
        """Persist compressed sidecar payloads for Agent Lab trace phase rows."""
        pass

    @abstractmethod
    async def get_conversation_parts(
        self,
        conversation_id: str,
        *,
        parent_call_id: str | None = "__unset__",
        limit: int | None = None,
        offset: int = 0,
        min_seq: int | None = None,
        part_type: str | None = None,
        part_types: Collection[str] | None = None,
        root_call_id: str | None = None,
        include_replaced: bool = False,
    ) -> list[ConversationPartData]:
        """Get conversation parts ordered by seq ASC.

        If parent_call_id is "__unset__", no parent_call_id filter is applied.
        If parent_call_id is None, only root parts (parent_call_id IS NULL) are returned.
        If min_seq is provided, only parts with seq > min_seq are returned.
        If part_type (exact), part_types (any-of set), or root_call_id are provided,
        only matching rows are returned.
        If ``include_replaced`` is true, the active-view filter is bypassed —
        used by cancellation paths that must see replaced-but-still-running
        rows (runtime execution state, not UI visibility).
        """
        pass

    @abstractmethod
    async def list_conversation_message_parts(
        self,
        conversation_id: str,
        *,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[ConversationPartData], int]:
        """List user/assistant text conversation parts and return ``(parts, total)``."""
        pass

    @abstractmethod
    async def count_visible_root_message_parts(self, conversation_id: str) -> int:
        """Count active root user/assistant message parts visible to users."""
        pass

    @abstractmethod
    async def get_conversation_parts_stats(self, conversation_id: str) -> dict[str, Any]:
        """Get aggregate stats (type counts, total, latest timestamp) in a single query."""
        pass

    @abstractmethod
    async def get_conversation_stream_change_token(self, conversation_id: str) -> dict[str, Any] | None:
        """Get cheap scalar fields that determine whether stream change state should refresh."""
        pass

    @abstractmethod
    async def get_parts_by_call_id(self, call_id: str) -> list[ConversationPartData]:
        """Get parts produced within a given call_id scope ordered by seq ASC."""
        pass

    @abstractmethod
    async def get_execution_request_by_call_id(self, conversation_id: str, call_id: str) -> ConversationPartData | None:
        """Get the active execution request part for a call_id scoped to one conversation."""
        pass

    @abstractmethod
    async def get_execution_response_by_call_id(
        self, conversation_id: str, call_id: str
    ) -> ConversationPartData | None:
        """Get the active execution response part for a call_id scoped to one conversation."""
        pass

    @abstractmethod
    async def get_tool_response_by_call_id(self, conversation_id: str, call_id: str) -> ConversationPartData | None:
        """Get the active tool_response part for a call_id scoped to one conversation."""
        pass

    @abstractmethod
    async def get_sub_agent_history_parts(
        self,
        conversation_id: str,
        tool_name: str,
        before_seq: int,
        *,
        limit: int | None = 1000,
        min_seq: int | None = None,
    ) -> list[ConversationPartData]:
        """Get prior sub-agent history parts for a conversation/tool before a seq cutoff."""
        pass

    @abstractmethod
    async def get_pending_injections(
        self,
        conversation_id: str,
        parent_call_id: str,
        exclude_part_ids: set[str] | None = None,
    ) -> list[ConversationPartData]:
        """Get injected user parts scoped to a sub-agent execution."""
        pass

    @abstractmethod
    async def get_conversation_part(
        self,
        part_id: str,
        *,
        session: Any | None = None,
    ) -> "ConversationPartData | None":
        """Fetch a single conversation part by id (regardless of replaced_at).

        Used by regenerate to validate the target user message exists
        before issuing the cascade-replace.
        """
        pass

    @abstractmethod
    async def mark_conversation_parts_replaced(
        self,
        conversation_id: str,
        from_seq: int,
        *,
        clear_metadata_keys: Sequence[str] = (),
    ) -> list[tuple[str, str | None]]:
        """Mark all unreplaced parts at or above ``from_seq`` as replaced.

        Returns ``(part_id, call_id)`` for each part updated (``call_id`` is
        ``None`` for parts with no agent call). Used by regenerate to
        cascade-supersede a user message and everything that followed it
        in a single statement before persisting the new turn, and to drive
        any artifacts those parts produced to a terminal status (matched by
        either the producing ``call_id`` or the replaced part's own row id).

        ``clear_metadata_keys`` lists JSONB keys to strip from
        ``conversations.metadata`` atomically with the cascade so cached
        per-turn state (e.g. the LLM ``last_response_id``) cannot survive
        a regenerate that fails before its replacement turn commits.
        """
        pass

    # Execution metrics operations
    @abstractmethod
    async def create_execution_metric(self, metric: ExecutionMetricData) -> ExecutionMetricData:
        """Create a new execution metric record."""
        pass

    @abstractmethod
    async def get_execution_metrics(self, call_id: str) -> list[ExecutionMetricData]:
        """Get execution metrics for a call."""
        pass

    @abstractmethod
    async def get_conversation_metrics(self, conversation_id: str) -> list[ExecutionMetricData]:
        """Get all execution metrics for a conversation."""
        pass

    @abstractmethod
    async def get_metrics_summary(self, conversation_id: str) -> dict[str, Any]:
        """Get aggregated metrics summary for a conversation."""
        pass

    # Attachment operations
    @abstractmethod
    async def create_attachment(self, attachment: AttachmentData) -> AttachmentData:
        """Create a new attachment record."""
        pass

    @abstractmethod
    async def get_attachment(self, attachment_id: str) -> AttachmentData | None:
        """Get an attachment by ID."""
        pass

    @abstractmethod
    async def get_conversation_attachments(
        self,
        conversation_id: str,
        file_type: str | None = None,
        limit: int = 100,
    ) -> list[AttachmentData]:
        """Get attachments for a conversation with optional filtering."""
        pass

    @abstractmethod
    async def update_attachment_part(
        self, attachment_id: str, part_id: str, conversation_id: str | None = None
    ) -> bool:
        """Link an attachment to a conversation part after the part is created."""
        pass

    @abstractmethod
    async def delete_attachment(self, attachment_id: str) -> bool:
        """Delete an attachment record."""
        pass

    @abstractmethod
    async def search_attachments(
        self,
        query: str = "",
        file_type: str | None = None,
        conversation_id: str | None = None,
        limit: int = 100,
    ) -> list[AttachmentData]:
        """Search attachments by filename substring, file type, and/or conversation."""
        pass

    @abstractmethod
    async def search_conversations(
        self,
        query: str,
        limit: int = 20,
        user_id: str | None = None,
        agent_id: str | None = None,
        attention_user_id: str | None = None,
        exclude_origin_type: str | None = None,
        min_score: float = 0.0,
    ) -> list[ConversationData]:
        """Search conversations by content."""
        pass

    @abstractmethod
    async def search_conversations_for_recall(
        self,
        query: str,
        *,
        user_id: str,
        agent_id: str,
        limit: int = 5,
        min_score: float = 0.0,
        exclude_origin_type: str | None = None,
    ) -> list[ConversationRecallMatch]:
        """Rank conversations by part-level FTS for the recall tool layer."""
        pass

    # Memory operations
    @abstractmethod
    async def get_memory(
        self,
        owner_user_id: str,
        memory_id: str,
    ) -> MemoryData | None:
        """Get an active memory by id."""
        pass

    @abstractmethod
    async def create_memory(
        self,
        owner_user_id: str,
        scope: str,
        agent_id: str | None,
        kind: str,
        content: str,
        *,
        content_embedding: list[float] | None = None,
    ) -> MemoryData:
        """Create a memory row, storing ``content_embedding`` for archival rows."""
        pass

    @abstractmethod
    async def update_memory(
        self,
        owner_user_id: str,
        memory_id: str,
        *,
        content: str | None = None,
        kind: str | None = None,
        content_embedding: list[float] | None = None,
    ) -> MemoryData | None:
        """Update an active memory by id, rewriting its ``content_embedding``.

        An update always changes content and/or kind, so the row's vector is
        always recomputed from the final state: ``content_embedding`` is the new
        archival vector, or ``None`` to clear it (core rows / archival→core).
        """
        pass

    @abstractmethod
    async def list_memories(
        self,
        owner_user_id: str,
        *,
        scope: str | None = None,
        agent_id: str | None = None,
        kind: str | None = None,
        limit: int | None = None,
        offset: int = 0,
    ) -> list[MemoryData]:
        """List active memories for a user, optionally filtered by scope/kind."""
        pass

    @abstractmethod
    async def count_memories(
        self,
        owner_user_id: str,
        *,
        scope: str | None = None,
        agent_id: str | None = None,
        kind: str | None = None,
    ) -> int:
        """Count active memories for a user, optionally filtered by scope/kind."""
        pass

    @abstractmethod
    async def delete_memory(
        self,
        owner_user_id: str,
        memory_id: str,
    ) -> bool:
        """Soft-delete an active memory."""
        pass

    @abstractmethod
    async def apply_memory_operations(
        self,
        owner_user_id: str,
        operations: Sequence[MemoryMutationData],
    ) -> list[MemoryData]:
        """Apply memory row mutations in one transaction."""
        pass

    @abstractmethod
    async def recall_archival_memories(
        self,
        user_id: str,
        query: str,
        *,
        agent_id: str | None = None,
        limit: int,
        min_score: float = 0.0,
        query_embedding: list[float] | None = None,
    ) -> "list[ArchivalMemoryMatch] | None":
        """Rank archival memories for ``user_id`` by hybrid (vector + FTS) recall.

        ``limit`` is required and must be a positive integer; callers own the
        cap (API/tool callers enforce their own public limits).

        When ``query`` is non-empty and ``query_embedding`` is provided the
        semantic (cosine, ``min_score``-floored) and keyword (FTS) branches are
        fused via RRF. An empty/whitespace query (or absent embedding) uses the
        keyword "return all" ordering alone.

        Returns ``None`` when the user has zero archival memories stored; an
        empty list means "memories exist but nothing cleared ``min_score``" so
        the tool surface can distinguish "no data" from "no match".
        """
        pass

    @abstractmethod
    async def select_archival_candidates(
        self,
        user_id: str,
        *,
        scope: str,
        agent_id: str | None,
        query_embedding: list[float],
        limit: int,
    ) -> list[MemoryData]:
        """Return the ``limit`` archival rows in one scope nearest ``query_embedding``."""
        pass

    @abstractmethod
    async def find_nearest_archival(
        self,
        user_id: str,
        *,
        scope: str,
        agent_id: str | None,
        query_embedding: list[float],
    ) -> tuple[str, float] | None:
        """Return the nearest archival row in one scope and its cosine similarity, or None."""
        pass

    # Wiki operations
    @abstractmethod
    async def get_wiki_page(self, owner_user_id: str, path: str) -> WikiPageData | None:
        """Get a user-owned wiki page by path."""
        pass

    @abstractmethod
    async def count_wiki_pages(self, owner_user_id: str) -> int:
        """Count wiki pages owned by a user."""
        pass

    @abstractmethod
    async def list_wiki_page_summaries(
        self,
        owner_user_id: str,
        *,
        prefix: str | None = None,
        limit: int,
    ) -> list[WikiPageSummaryData]:
        """List lightweight wiki page metadata, optionally narrowed by path prefix."""
        pass

    @abstractmethod
    async def list_wiki_directory_summaries(
        self,
        owner_user_id: str,
        *,
        limit: int,
    ) -> list[WikiDirectorySummaryData]:
        """List top-level wiki directory page counts."""
        pass

    @abstractmethod
    async def list_wiki_tree_entries(
        self,
        owner_user_id: str,
        *,
        prefix: str | None = None,
        limit: int,
    ) -> list[WikiTreeEntryData]:
        """List immediate child directories and pages under a wiki prefix."""
        pass

    @abstractmethod
    async def search_wiki_page_candidates(
        self,
        owner_user_id: str,
        query: str,
        *,
        prefix: str | None = None,
        limit: int,
    ) -> list[WikiPageData]:
        """Return bounded wiki pages whose path or content contains query."""
        pass

    @abstractmethod
    async def upsert_wiki_page(
        self,
        owner_user_id: str,
        path: str,
        content: str,
        *,
        expected_updated_at: datetime | None = None,
        check_cas: bool = False,
    ) -> WikiPageData | None:
        """Create or update a wiki page, optionally guarded by updated_at CAS."""
        pass

    @abstractmethod
    async def delete_wiki_page(
        self,
        owner_user_id: str,
        path: str,
        *,
        expected_updated_at: datetime,
    ) -> bool | None:
        """Delete a wiki page.

        Returns True when deleted, False when missing, and None when the
        expected_updated_at CAS check fails.
        """
        pass

    # Agent operations
    @abstractmethod
    async def create_agent(self, agent: "AgentConfig") -> "AgentConfig":
        """Create a new agent."""
        pass

    @abstractmethod
    async def get_agent(self, agent_id: str) -> "AgentConfig | None":
        """Get an agent by ID."""
        pass

    @abstractmethod
    async def get_agent_by_name(self, name: str) -> "AgentConfig | None":
        """Get an agent by name."""
        pass

    @abstractmethod
    async def update_agent(self, agent_id: str, updates: dict[str, Any]) -> "AgentConfig | None":
        """Update an agent."""
        pass

    @abstractmethod
    async def list_agents(
        self, limit: int | None = 50, offset: int = 0, active_only: bool = True
    ) -> list["AgentConfig"]:
        """List agents with pagination."""
        pass

    @abstractmethod
    async def delete_agent(self, agent_id: str) -> bool:
        """Delete an agent."""
        pass

    @abstractmethod
    async def search_agents(self, query: str, limit: int = 20) -> list["AgentConfig"]:
        """Search agents by name or description."""
        pass

    @abstractmethod
    async def count_agents(self) -> int:
        """Return the total number of agents."""
        pass

    # Agent-tool assignment operations
    @abstractmethod
    async def assign_tool_to_agent(self, agent_id: str, tool_name: str, config: dict[str, Any] | None = None) -> bool:
        """Assign a tool to an agent."""
        pass

    @abstractmethod
    async def unassign_tool_from_agent(self, agent_id: str, tool_name: str) -> bool:
        """Remove a tool assignment from an agent."""
        pass

    @abstractmethod
    async def update_agent_tool_config(self, agent_id: str, tool_name: str, config_patch: dict[str, Any]) -> bool:
        """Merge a config patch into an agent tool assignment."""
        pass

    # Agent-resource assignment operations
    @abstractmethod
    async def assign_knowledge_base(self, agent_id: str, knowledge_base_id: str) -> bool:
        """Assign a knowledge base to an agent."""
        pass

    @abstractmethod
    async def unassign_knowledge_base(self, agent_id: str, knowledge_base_id: str) -> bool:
        """Remove a knowledge base assignment from an agent."""
        pass

    @abstractmethod
    async def get_knowledge_bases(self, agent_id: str) -> list[str]:
        """Return knowledge base IDs assigned to an agent."""
        pass

    @abstractmethod
    async def assign_skill(self, agent_id: str, skill_id: str) -> bool:
        """Assign a skill to an agent."""
        pass

    @abstractmethod
    async def assign_skill_if_absent(self, agent_id: str, skill_id: str) -> bool:
        """Assign a skill only when no active or inactive row exists."""
        pass

    @abstractmethod
    async def unassign_skill(self, agent_id: str, skill_id: str) -> bool:
        """Remove a skill assignment from an agent."""
        pass

    @abstractmethod
    async def get_skills(self, agent_id: str) -> list[str]:
        """Return skill IDs assigned to an agent."""
        pass

    @abstractmethod
    async def assign_artifact(self, agent_id: str, artifact_id: str) -> bool:
        """Assign an artifact type to an agent."""
        pass

    @abstractmethod
    async def assign_artifact_if_absent(self, agent_id: str, artifact_id: str) -> bool:
        """Assign an artifact type only when no active or inactive row exists."""
        pass

    @abstractmethod
    async def unassign_artifact(self, agent_id: str, artifact_id: str) -> bool:
        """Remove an artifact type assignment from an agent."""
        pass

    @abstractmethod
    async def get_artifacts(self, agent_id: str) -> list[str]:
        """Return artifact type IDs assigned to an agent."""
        pass

    @abstractmethod
    async def get_agent_names_by_skill(self, skill_ids: list[str]) -> dict[str, list[str]]:
        """Return agent names assigned to each skill ID."""
        pass

    @abstractmethod
    async def get_agent_names_by_artifact(self, artifact_ids: list[str]) -> dict[str, list[str]]:
        """Return agent names assigned to each artifact type ID."""
        pass

    # Skill catalog operations
    @abstractmethod
    async def upsert_db_skill(
        self,
        *,
        id: str,
        name: str,
        description: str,
        body: str,
        tags: list[str] | None = None,
        files: dict[str, str] | None = None,
        created_by_user_id: str | None = None,
        is_system_skill: bool = False,
    ) -> dict[str, Any]:
        """Create or replace a skill catalog row."""
        pass

    @abstractmethod
    async def get_db_skill(
        self,
        *,
        id: str | None = None,
        name: str | None = None,
        include_disabled: bool = False,
    ) -> dict[str, Any] | None:
        """Get a skill catalog row by ID or name."""
        pass

    @abstractmethod
    async def list_db_skills(self, *, include_disabled: bool = False) -> list[dict[str, Any]]:
        """List active skill catalog rows."""
        pass

    @abstractmethod
    async def create_db_skill(
        self,
        *,
        name: str,
        description: str,
        body: str,
        tags: list[str] | None = None,
        files: dict[str, str] | None = None,
        created_by_user_id: str | None,
    ) -> dict[str, Any]:
        """Create a new skill catalog row."""
        pass

    @abstractmethod
    async def update_db_skill(
        self,
        skill_id: str,
        *,
        description: str | None = None,
        body: str | None = None,
        tags: list[str] | None = None,
        upsert_files: dict[str, str] | None = None,
        delete_file_paths: list[str] | None = None,
        expected_revision: int | None = None,
    ) -> dict[str, Any] | None:
        """Update a skill catalog row."""
        pass

    @abstractmethod
    async def delete_db_skill(self, skill_id: str) -> bool:
        """Soft-delete a skill catalog row."""
        pass

    @abstractmethod
    async def set_db_skill_available(self, skill_id: str, available: bool) -> dict[str, Any] | None:
        """Set catalog availability for an active skill row."""
        pass

    # Artifact type catalog operations
    @abstractmethod
    async def upsert_db_artifact(
        self,
        *,
        id: str,
        name: str,
        description: str,
        body: str,
        label: str,
        icon: str,
        default_status: str = "Draft",
        in_progress_status: str = "",
        actions: dict[str, str | None] | None = None,
        requires_review: bool = False,
        review_resolves_on: Sequence[str] | None = None,
        supports_streaming: bool = True,
        display_mode: str = "panel",
        summarizer_name: str | None = None,
        created_by_user_id: str | None = None,
    ) -> dict[str, Any]:
        """Create or replace an artifact type catalog row."""
        pass

    @abstractmethod
    async def get_db_artifact(
        self,
        *,
        id: str | None = None,
        name: str | None = None,
        include_disabled: bool = False,
    ) -> dict[str, Any] | None:
        """Get an artifact type catalog row by ID or name."""
        pass

    @abstractmethod
    async def list_db_artifacts(self, *, include_disabled: bool = False) -> list[dict[str, Any]]:
        """List active artifact type catalog rows."""
        pass

    @abstractmethod
    async def create_db_artifact(
        self,
        *,
        name: str,
        description: str,
        body: str,
        label: str,
        icon: str = "sparkles",
        default_status: str = "Draft",
        in_progress_status: str = "",
        actions: dict[str, str | None] | None = None,
        requires_review: bool = False,
        review_resolves_on: Sequence[str] | None = None,
        supports_streaming: bool = True,
        display_mode: str = "panel",
        summarizer_name: str | None = None,
        created_by_user_id: str | None,
    ) -> dict[str, Any]:
        """Create a new artifact type catalog row."""
        pass

    @abstractmethod
    async def create_db_artifact_assigned_to_agent(
        self,
        *,
        agent_id: str,
        name: str,
        description: str,
        body: str,
        label: str,
        icon: str = "sparkles",
        default_status: str = "Draft",
        in_progress_status: str = "",
        actions: dict[str, str | None] | None = None,
        requires_review: bool = False,
        review_resolves_on: Sequence[str] | None = None,
        supports_streaming: bool = True,
        display_mode: str = "panel",
        summarizer_name: str | None = None,
        created_by_user_id: str | None,
    ) -> dict[str, Any]:
        """Create a new artifact type catalog row and active agent assignment atomically."""
        pass

    @abstractmethod
    async def update_db_artifact(
        self,
        artifact_id: str,
        *,
        description: str | None = None,
        body: str | None = None,
        label: str | None = None,
        icon: str | None = None,
        default_status: str | None = None,
        in_progress_status: str | None = None,
        actions: dict[str, str | None] | None = None,
        requires_review: bool | None = None,
        review_resolves_on: Sequence[str] | None = None,
        supports_streaming: bool | None = None,
        display_mode: str | None = None,
        summarizer_name: str | None = None,
    ) -> dict[str, Any] | None:
        """Update an artifact type catalog row."""
        pass

    @abstractmethod
    async def delete_db_artifact(self, artifact_id: str) -> bool:
        """Soft-delete an artifact type catalog row."""
        pass

    @abstractmethod
    async def set_db_artifact_available(self, artifact_id: str, available: bool) -> dict[str, Any] | None:
        """Set catalog availability for an active artifact type row."""
        pass

    # User settings operations
    @abstractmethod
    async def get_user_settings(self, user_id: str) -> UserSettingsData | None:
        """Get user settings by Auth0 user ID."""
        pass

    @abstractmethod
    async def upsert_user_settings(self, user_id: str, settings: dict[str, Any]) -> UserSettingsData:
        """Create or update user settings.

        Args:
            user_id: Auth0 user ID string
            settings: Settings dictionary
        """
        pass

    # Prompt config operations
    @abstractmethod
    async def get_prompt_config(self, agent_id: str, user_id: str | None) -> PromptConfigData | None:
        """Get a prompt config row for an agent/user scope."""
        pass

    @abstractmethod
    async def list_prompt_configs_for_user(self, user_id: str) -> list[PromptConfigData]:
        """List user-specific prompt configs."""
        pass

    @abstractmethod
    async def list_prompt_default_configs(self) -> list[PromptConfigData]:
        """List tenant-default prompt configs."""
        pass

    @abstractmethod
    async def upsert_prompt_config(
        self,
        *,
        agent_id: str,
        user_id: str | None,
        static_block_ids: list[str],
        dynamic_block_ids: list[str],
        custom_instructions: str | None,
        created_by_user_id: str | None,
    ) -> PromptConfigData:
        """Create or update a prompt config row."""
        pass

    @abstractmethod
    async def delete_prompt_config(self, agent_id: str, user_id: str | None) -> bool:
        """Delete a prompt config row for an agent/user scope."""
        pass

    # Prompt block operations
    @abstractmethod
    async def create_prompt_block(
        self,
        *,
        name: str,
        description: str,
        message: str,
        block_type: str,
        mode: str,
        scope: str,
        tags: list[str],
        order: int | None,
        ttl: int | None,
        agents: list[str],
        body: str | None,
        enabled: bool,
        created_by_user_id: str | None,
    ) -> PromptBlockData:
        """Create a DB-backed prompt block."""
        pass

    @abstractmethod
    async def get_prompt_block(self, name: str) -> PromptBlockData | None:
        """Get a DB-backed prompt block by name."""
        pass

    @abstractmethod
    async def list_prompt_blocks(self, agent_name: str | None = None) -> list[PromptBlockData]:
        """List active DB-backed prompt blocks, optionally filtered by agent name."""
        pass

    @abstractmethod
    async def update_prompt_block(self, name: str, updates: dict[str, Any]) -> PromptBlockData | None:
        """Update a DB-backed prompt block by name."""
        pass

    @abstractmethod
    async def delete_prompt_block(self, name: str) -> bool:
        """Soft-delete a DB-backed prompt block by name."""
        pass

    # Access control operations
    @abstractmethod
    async def verify_conversation_access(
        self,
        conversation_id: str,
        user_id: str | None = None,
        *,
        required_access_level: str = "viewer",
    ) -> bool:
        """Verify tenant-local conversation existence or user grant access."""
        pass

    @abstractmethod
    async def mark_conversation_read(self, conversation_id: str, user_id: str) -> datetime | None:
        """Stamp ``last_read_at`` in per-user conversation state.

        Returns the new ``last_read_at`` timestamp on success, or ``None`` if the
        conversation does not exist or is not grant-visible to the caller.
        """
        pass

    # Artifact operations
    @abstractmethod
    async def create_artifact(self, artifact: "ArtifactData") -> "ArtifactData":
        """Create a new artifact."""
        pass

    @abstractmethod
    async def create_artifact_with_system_events(
        self,
        artifact: "ArtifactData",
        system_events: Sequence[dict[str, Any]],
    ) -> "ArtifactData":
        """Create a new artifact and upsert deterministic system-event parts in one transaction."""
        pass

    @abstractmethod
    async def get_artifact(self, artifact_id: str) -> "ArtifactData | None":
        """Get an artifact by ID."""
        pass

    @abstractmethod
    async def get_artifacts_by_conversation(self, conversation_id: str) -> list["ArtifactData"]:
        """Get all artifacts for a conversation, ordered by ``(created_at, id)`` ascending."""
        pass

    @abstractmethod
    async def get_artifacts_by_type(
        self,
        artifact_type: str,
        conversation_id: str | None = None,
    ) -> list["ArtifactData"]:
        """Get artifacts filtered by type, optionally scoped to a conversation.

        Ordered by ``(created_at, id)`` ascending.
        """
        pass

    @abstractmethod
    async def get_artifacts_by_creator_part_ids(
        self,
        conversation_id: str,
        part_ids: Sequence[str],
        *,
        exclude_artifact_types: Sequence[str] = (),
    ) -> list["ArtifactData"]:
        """Get a conversation's artifacts created or updated by one of ``part_ids``.

        Ordered by ``(created_at, id)`` ascending.
        """
        pass

    @abstractmethod
    async def list_artifacts_for_user(
        self,
        user_id: str,
        *,
        artifact_type: str | None = None,
        state: str | None = None,
        exclude_artifact_types: Sequence[str] = (),
        limit: int = 50,
        offset: int = 0,
    ) -> list["ArtifactData"]:
        """List artifacts in conversations visible to a user."""
        pass

    @abstractmethod
    async def count_artifacts_for_user(
        self,
        user_id: str,
        *,
        artifact_type: str | None = None,
        state: str | None = None,
        exclude_artifact_types: Sequence[str] = (),
    ) -> int:
        """Count artifacts matching ``list_artifacts_for_user`` filters."""
        pass

    @abstractmethod
    async def delete_artifact(self, artifact_id: str) -> bool:
        """Delete an artifact instance by ID."""
        pass

    @abstractmethod
    async def update_artifact_state(self, artifact_id: str, state: dict[str, Any]) -> "ArtifactData | None":
        """Update an artifact's state (user interaction state like sent, cancelled, etc.)."""
        pass

    @abstractmethod
    async def update_artifact_state_and_system_events(
        self,
        artifact_id: str,
        state: dict[str, Any],
        system_events: Sequence[dict[str, Any]] = (),
        *,
        system_event_builder: ArtifactStateSystemEventBuilder | None = None,
    ) -> tuple["ArtifactData | None", dict[str, Any]]:
        """Update artifact state and upsert deterministic system-event parts in one transaction."""
        pass

    @abstractmethod
    async def update_artifact_state_and_system_events_if_matches(
        self,
        artifact_id: str,
        state: dict[str, Any],
        expected_state: dict[str, Any],
        system_events: Sequence[dict[str, Any]] = (),
        *,
        system_event_builder: ArtifactStateSystemEventBuilder | None = None,
    ) -> tuple["ArtifactData | None", dict[str, Any], bool]:
        """Update artifact state and system events only when selected current state values match."""
        pass

    @abstractmethod
    async def update_artifact_state_if_matches(
        self,
        artifact_id: str,
        state: dict[str, Any],
        expected_state: dict[str, Any],
    ) -> tuple["ArtifactData | None", dict[str, Any], bool]:
        """Update artifact state only when selected current state values match."""
        pass

    @abstractmethod
    async def update_artifact_content(
        self,
        artifact_id: str,
        content: dict[str, Any],
        updated_by_part_id: str,
        expected_version: int | None = None,
        merge_content: bool = False,
        merge_content_base: dict[str, Any] | None = None,
        bump_conversation_activity: bool = True,
    ) -> "ArtifactData | None":
        """Update an artifact's content (agent updating an existing artifact).

        Args:
            expected_version: If set, reject when the stored content's ``version``
                field doesn't match (optimistic locking within the same transaction).
            merge_content: If true, merge ``content`` into the locked current content
                instead of replacing the whole object.
            merge_content_base: Optional starting content snapshot. When provided
                with ``merge_content``, each key is updated only if the locked
                current value still matches the starting value. Missing keys are
                distinguished from explicit null values.
            bump_conversation_activity: If true, refresh the parent
                conversation's activity/replay metadata after the artifact write.
                Partial streaming checkpoints should pass false.
        """
        pass

    @abstractmethod
    async def update_artifact_content_with_system_events(
        self,
        artifact_id: str,
        content: dict[str, Any],
        updated_by_part_id: str,
        system_events: Sequence[dict[str, Any]] = (),
        expected_version: int | None = None,
        preserve_content_keys: Sequence[str] = (),
        *,
        system_event_builder: ArtifactSystemEventBuilder | None = None,
    ) -> "ArtifactData | None":
        """Update artifact content and upsert deterministic system-event parts in one transaction."""
        pass

    @abstractmethod
    async def update_artifact_content_state_with_system_events(
        self,
        artifact_id: str,
        content: dict[str, Any],
        state: dict[str, Any],
        updated_by_part_id: str,
        system_events: Sequence[dict[str, Any]] = (),
        expected_version: int | None = None,
        *,
        system_event_builder: ArtifactSystemEventBuilder | None = None,
    ) -> "ArtifactData | None":
        """Update artifact content/state and upsert deterministic system-event parts in one transaction."""
        pass
