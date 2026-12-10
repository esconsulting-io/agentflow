"""
Database contracts and row models for AgentFlow.

PostgreSQL is the only in-repo database implementation; package-level compatibility
aliases live in ``framework.database``.
"""

from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Annotated, Any, Literal, Self, TypeAlias, TypedDict

from pydantic import BaseModel, ConfigDict, Field, model_validator

from config import environment as envvars
from config.env_types import env_bool
from framework.conversation_scope import ConversationCreationScope
from framework.json_types import JsonObject
from framework.models.enums import AGENT_CHAT_ORIGIN_TYPE, SYSTEM_CHAT_ORIGIN_TYPE, ExecutionType


class AsyncpgPgbouncerConnectArgs(TypedDict, total=False):
    """``asyncpg.connect`` keyword arguments pgbouncer transaction pooling requires."""

    statement_cache_size: int


# asyncpg connect_args required behind pgbouncer in transaction pool mode:
# pgbouncer rebinds the server connection between transactions, so asyncpg's
# per-connection prepared-statement cache can land on a backend that has
# never seen the cached name (or has an unrelated one under the same name)
# and fail with 'prepared statement "__asyncpg_stmt_xxx" already exists'.
# Keep this constant importable for existing callers. Use
# asyncpg_pgbouncer_connect_args(...) when the caller needs to decide whether
# the deployment is actually behind pgbouncer.
ASYNCPG_PGBOUNCER_CONNECT_ARGS: AsyncpgPgbouncerConnectArgs = {"statement_cache_size": 0}


# Per-tenant SQLAlchemy pool defaults, shared by the engine builder
# (framework/database/connection.py), the ``DatabaseConfig`` field defaults
# below, and the admission-limit validation
# (framework/database/tenant_registry.py) so the invariant check and the pool
# it guards can never disagree about the defaults. Base pool slots are held
# while idle; overflow slots are opened for bursts and closed on return, so
# burst capacity lives in overflow. The admission limit must stay at or below
# pool + overflow — validated when the managed tenant registry is constructed
# with the registry enabled.
DB_POOL_SIZE_DEFAULT = 1
DB_MAX_OVERFLOW_DEFAULT = 10


def parse_env_int(name: str, default: int, *, minimum: int) -> int:
    """Read an integer env var, holding it to ``minimum``.

    An unparseable or out-of-bounds value raises rather than falling back to the
    default: a typo in a pool/concurrency knob must not silently ship the
    shipped-default sizing under an operator who believes they retuned it.
    """
    raw = envvars.read_env(name)
    if raw is None:
        return default
    try:
        value = int(raw.strip())
    except ValueError as exc:
        raise ValueError(f"{name} must be an integer") from exc
    if value < minimum:
        raise ValueError(f"{name} must be greater than or equal to {minimum}")
    return value


class _PgbouncerMode:
    """``DB_PGBOUNCER_MODE``, parsed on first use and then fixed for the process."""

    __slots__ = ("value",)

    def __init__(self) -> None:
        self.value: bool | None = None

    def enabled(self) -> bool:
        if self.value is None:
            self.value = env_bool("DB_PGBOUNCER_MODE", default=False)
        return self.value


_pgbouncer_mode = _PgbouncerMode()


def db_pgbouncer_mode_enabled() -> bool:
    """Return whether this deployment uses pgbouncer transaction pooling."""
    return _pgbouncer_mode.enabled()


def asyncpg_pgbouncer_connect_args(enabled: bool) -> AsyncpgPgbouncerConnectArgs:
    """Return asyncpg connect args required only for pgbouncer mode."""
    if enabled:
        return ASYNCPG_PGBOUNCER_CONNECT_ARGS.copy()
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


class ConversationMetricsSummaryData(TypedDict):
    total_tokens: int
    input_tokens: int
    output_tokens: int
    total_cost: float
    llm_calls: int
    total_executions: int
    successful_executions: int
    success_rate: float


class PromptBlockUsageData(TypedDict):
    """An agent whose prompt composition selects a block, and whether it holds an agent-owned override."""

    id: str
    name: str
    has_override: bool


class DefinitionDocumentData(TypedDict):
    """A retained agent or prompt definition and the SHA-256 of its canonical JSON."""

    definition: JsonObject
    sha256: str


SLACK_THREAD_ORIGIN_TYPE = "slack_thread"
TEAMS_THREAD_ORIGIN_TYPE = "teams_thread"
AGENT_LAB_ORIGIN_TYPE = "agent_lab"
EXPERIMENT_ORIGIN_TYPE = "experiment"
WORKFLOW_CHAT_ORIGIN_TYPE = "workflow_chat"
CONVERSATION_ORIGIN_TYPES = frozenset(
    {
        "user_chat",
        "embedded_chat",
        WORKFLOW_CHAT_ORIGIN_TYPE,
        SYSTEM_CHAT_ORIGIN_TYPE,
        AGENT_CHAT_ORIGIN_TYPE,
        "direct_tool_chat",
        "direct_sub_agent_chat",
        AGENT_LAB_ORIGIN_TYPE,
        EXPERIMENT_ORIGIN_TYPE,
        SLACK_THREAD_ORIGIN_TYPE,
        TEAMS_THREAD_ORIGIN_TYPE,
    }
)
ConversationOriginType: TypeAlias = Literal[
    "user_chat",
    "embedded_chat",
    "workflow_chat",
    "system_chat",
    "agent_chat",
    "direct_tool_chat",
    "direct_sub_agent_chat",
    "agent_lab",
    "experiment",
    "slack_thread",
    "teams_thread",
]
# Origin types whose conversations are surfaced to a human in the chat UI and
# must therefore carry a human-readable title. ``workflow_chat`` belongs here:
# a workflow-node chat is openable and continuable by the delegated user.
# Excludes the headless kinds — ``system_chat`` (background jobs), ``agent_chat``
# (headless agent runs) and the raw API surfaces (``direct_tool_chat``,
# ``direct_sub_agent_chat``).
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


ATTACHMENT_REFERENCE_IDS_METADATA_KEY = "attachment_reference_ids"


class ArtifactContentConflict(ValueError):
    """Saved artifact content no longer matches the snapshot being revised."""


class ArtifactCatalogChangedError(RuntimeError):
    """The artifact definition changed after its policy was loaded."""


class ConversationTruncationBlocked(RuntimeError):
    """An execution still owns work in the conversation tail being replaced."""


class AttachmentLinkingError(ValueError):
    """Raised when a conversation part cannot atomically claim its attachments.

    ``already_linked_ids`` contains existing attachment links that can be
    represented as message references. Missing attachment IDs remain in
    ``attachment_ids`` and fail closed at the request boundary.
    """

    def __init__(self, attachment_ids: Sequence[str], *, already_linked_ids: Sequence[str] = ()):
        self.attachment_ids = tuple(attachment_ids)
        self.already_linked_ids = tuple(already_linked_ids)
        super().__init__("One or more attachments could not be linked to the message.")


def json_object_arg(value: JsonObject | None, field_name: str) -> JsonObject:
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
) -> tuple[ConversationGrantGranteeType, str, ConversationGrantAccessLevel]:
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

    if grantee_type not in ("user", "tenant"):
        raise ValueError("Conversation grant grantee_type must be 'user' or 'tenant'")
    if access_level not in ("owner", "editor", "viewer"):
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
    pool_size: int = DB_POOL_SIZE_DEFAULT
    max_overflow: int = DB_MAX_OVERFLOW_DEFAULT
    pool_timeout: int = 30
    pool_recycle: int = 3600
    pool_pre_ping: bool = True
    pool_use_lifo: bool = True
    echo: bool = False  # SQLAlchemy echo for debugging
    pgbouncer_mode: bool = False


@dataclass(frozen=True, slots=True)
class ConversationHistoryCursor:
    """Fresh replay versions, without sidebar/run/access projections."""

    structural_version: int
    append_seq: int


class ConversationData(BaseModel):
    """Data structure for conversation records."""

    id: str
    owner_user_id: str | None = None  # Auth0 user ID string
    title: str | None = None
    agent_id: str | None = None
    metadata: JsonObjectBag = Field(default_factory=dict)
    origin_type: ConversationOriginType
    origin_id: str | None = None
    origin_metadata: dict[str, Any] | None = None
    scope_partition_key: str | None = None
    creation_scope: ConversationCreationScope | None = None
    last_read_at: datetime | None = None
    # Bumped only by user-visible parts (see ``is_user_visible_part``). The
    # SPA's unread-dot compares ``last_read_at`` against this — not
    # ``updated_at`` — so background tool/system/sub-agent activity does not
    # re-flag a chat the user has already read.
    last_message_at: datetime | None = None
    created_at: datetime
    updated_at: datetime
    # NULL = live; set when the owner archives the conversation.
    archived_at: datetime | None = None
    replay_version: int = 0
    append_seq: int = 0
    structural_version: int = 0
    has_active_generation: bool = False
    message_count: int | None = None
    has_positive_feedback: bool = False
    has_negative_feedback: bool = False
    latest_run_status: ConversationRunStatus | None = None
    attention_status: ConversationAttentionStatus | None = None
    active_goal_attention_since: datetime | None = None
    access_level: ConversationGrantAccessLevel | None = None
    access_grants: list["ConversationGrantData"] = Field(default_factory=list)
    context_refs: list["ConversationContextRefData"] = Field(default_factory=list)

    @property
    def is_active(self) -> bool:
        """The conversation is live (not archived); the wire's ``is_active`` field."""
        return self.archived_at is None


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
    around that anchor for the agent. ``snippet`` is the match-centred
    ``ts_headline`` excerpt of that part, shown in place of a long anchor record.
    """

    conversation: ConversationData
    anchor_seq: int
    score: float
    snippet: str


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


class GoalBackgroundTurnCountsData(TypedDict):
    """Aggregate hidden goal-run counts for budget enforcement."""

    daily_count: int
    total_count: int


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
    value: JsonObjectBag = Field(default_factory=dict)
    created_at: datetime
    updated_at: datetime
    resolved_at: datetime | None = None


AGENT_TEXT_PART_TYPE = "agent_text"

# Compare variants are distinct root executions of ONE user turn. Variant 0
# keeps the turn's own root_call_id and later variants are suffixed "__v1",
# "__v2". Defined here because the timeline, the LLM history rebuilder, and the
# conversation service all parse this format and must not drift apart.
COMPARE_VARIANT_ROOT_CALL_ID_SEPARATOR = "__v"


def split_compare_variant_root_call_id(root_call_id: str | None) -> tuple[str, int] | None:
    """Split a variant handle into (base, index), or None if it is not one.

    Only a numeric suffix counts, so a handle that merely contains the
    separator is left alone.
    """
    if not isinstance(root_call_id, str) or not root_call_id:
        return None
    base, separator, suffix = root_call_id.partition(COMPARE_VARIANT_ROOT_CALL_ID_SEPARATOR)
    if not separator or not base or not suffix.isdigit():
        return None
    return base, int(suffix)


def compare_variant_group(root_call_id: str | None) -> str | None:
    """Group key for a root execution: its variant base, or itself."""
    if not isinstance(root_call_id, str) or not root_call_id:
        return None
    split = split_compare_variant_root_call_id(root_call_id)
    return split[0] if split else root_call_id


def compare_variant_index(root_call_id: str | None) -> int:
    """Variant position for a root execution. Variant 0 owns the turn handle."""
    split = split_compare_variant_root_call_id(root_call_id)
    return split[1] if split else 0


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
        "pending_reflection",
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
    "pending_reflection",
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
    # streamed assistant response is being durably checkpointed; drafts stored
    # by the retired reflection stage read as pending_reflection.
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


def conversation_part_attachment_reference_ids(part: ConversationPartData) -> tuple[str, ...]:
    """Return attachment IDs durably referenced by an active user message."""
    if part.part_type != "user" or part.replaced_at is not None:
        return ()

    reference_ids = part.extra_metadata.get(ATTACHMENT_REFERENCE_IDS_METADATA_KEY)
    attachment_snapshots = part.enrichment_data.get("attachments") if isinstance(part.enrichment_data, dict) else None
    if not isinstance(reference_ids, list) or not isinstance(attachment_snapshots, list):
        return ()

    snapshot_ids = {
        snapshot.get("file_id")
        for snapshot in attachment_snapshots
        if isinstance(snapshot, dict) and isinstance(snapshot.get("file_id"), str)
    }
    return tuple(file_id for file_id in reference_ids if isinstance(file_id, str) and file_id in snapshot_ids)


def is_trace_phase_request_part_type(part_type: str | None) -> bool:
    return part_type == TRACE_PHASE_REQUEST_PART_TYPE


def is_trace_phase_response_part_type(part_type: str | None) -> bool:
    return part_type == TRACE_PHASE_RESPONSE_PART_TYPE


USER_VISIBLE_PART_TYPES = frozenset({"user", AGENT_TEXT_PART_TYPE})
VISIBILITY_SUPPRESSING_FLAGS = ("ui_hidden", "hidden", "injected")
VISIBILITY_TRUTHY_STRING_FLAG_VALUES = ("true", "1", "yes")
_TRUTHY_STRING_FLAG_VALUES = frozenset(VISIBILITY_TRUTHY_STRING_FLAG_VALUES)


def is_user_visible_part(
    part_type: str | None,
    *,
    parent_call_id: str | None,
    extra_metadata: JsonObject | None,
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
    total_cost: Decimal = Decimal(0)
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


class PromptBlockShadowMutation(TypedDict):
    """One materialized Prompt Builder mutation of an agent-owned prompt block shadow.

    ``upsert`` writes every field of the shadow (creating it on first use); ``reset`` retires it. Unset placement
    and metadata fields are already resolved from the shared block or code registration.
    """

    action: Literal["upsert", "reset"]
    owner_scope: dict[str, str] | None
    block_id: str
    expected_revision: int | None
    body: str | None
    description: str
    message: Literal["system", "user"]
    type: Literal["static", "dynamic"]
    mode: Literal["cached", "real_time"]
    scope: Literal["conversation", "turn"]
    tags: list[str]
    order: int | None
    ttl: int | None
    available: bool


class PromptConfigData(BaseModel):
    """Data structure for persisted prompt assembly config."""

    id: str
    agent_id: str
    user_id: str | None = None
    block_ids: list[str]
    custom_instructions: str | None = None
    configuration_source: Literal["system_default", "tenant_custom", "user_override"] = "system_default"
    revision: int = 1
    created_by_user_id: str | None = None
    created_at: datetime
    updated_at: datetime


class PromptBlockDefinition(BaseModel):
    """The fields of a prompt block row that prompt composition reads: catalog, preview and runtime.

    Every value is validated once, where the definition is built. ``body`` is ``None`` for a dynamic block with a
    code builder, and for a static row read without its body.
    """

    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)

    name: str
    description: str
    message: Literal["system", "user"]
    type: Literal["static", "dynamic"]
    mode: Literal["cached", "real_time"]
    scope: Literal["conversation", "turn"]
    tags: list[str]
    order: int | None
    ttl: int | None
    agents: list[str]
    owner_agent_id: str | None
    owner_scope: dict[str, str] | None
    body: str | None
    available: bool
    revision: int

    @model_validator(mode="after")
    def _validate_prompt_block(self) -> Self:
        from framework.prompts.agent_targets import (  # noqa: PLC0415  # LAYER-1: prompts.agent_targets imports framework.database back (cycle)
            validate_prompt_block_agents,
        )
        from framework.prompts.block_registry import (  # noqa: PLC0415  # LAYER-1: prompts.block_registry imports framework.database back (cycle)
            validate_prompt_block_name,
            validate_prompt_block_placement,
            validate_prompt_mode,
            validate_prompt_tags,
        )

        validate_prompt_block_name(self.name)
        validate_prompt_tags(self.tags)
        validate_prompt_mode(self.mode, default="cached")
        validate_prompt_block_placement(scope=self.scope, message=self.message, block_name=self.name)
        validate_prompt_block_agents(self.agents, allow_empty=True)
        if self.revision < 1:
            raise ValueError("revision must be a positive integer")
        if self.body is not None and not self.body.strip():
            raise ValueError("body cannot be blank")
        return self


class PromptBlockData(PromptBlockDefinition):
    """A persisted prompt block row."""

    id: str
    previous: dict[str, Any] | None
    created_by_user_id: str | None
    created_at: Annotated[datetime, Field(strict=False)]
    updated_at: Annotated[datetime, Field(strict=False)]


class PromptRevisionConflict(RuntimeError):
    """Atomic prompt mutation failed optimistic revision validation."""

    def __init__(
        self,
        *,
        resource_id: str,
        current_revision: int | None,
        last_updated: datetime | None = None,
        updated_by: str | None = None,
    ) -> None:
        super().__init__(f"Prompt revision conflict for {resource_id}")
        self.resource_id = resource_id
        self.current_revision = current_revision
        self.last_updated = last_updated
        self.updated_by = updated_by


class PromptBlockReferenced(RuntimeError):
    """Prompt block delete blocked: active prompt configs still select it."""

    def __init__(self, *, block_name: str, agent_ids: list[str]) -> None:
        super().__init__(f"Prompt block {block_name!r} is selected by active agent configurations")
        self.block_name = block_name
        self.agent_ids = agent_ids


class MemoryEmbeddingModelChanged(RuntimeError):
    """An archival re-embedding batch belongs to a superseded tenant model."""


class MemoryContentConflict(ValueError):
    """A conditional memory update was based on an obsolete saved version."""


class MemoryBudgetExceeded(ValueError):
    """A core memory write would push its scope past the core prompt budget."""


class MemoryData(BaseModel):
    """Data structure for a user-owned memory row."""

    id: str
    owner_user_id: str
    scope: Literal["user", "agent"]
    agent_id: str | None = None
    kind: Literal["core", "archival"]
    content: str
    source_conversation_id: str | None = None
    scope_partition_key: str | None = None
    valid_until: datetime | None = None
    content_embedding_model: str | None = None
    created_at: datetime
    updated_at: datetime


MemoryCreateOutcome = Literal["created", "unchanged_duplicate"]


class MemoryCreateResult(BaseModel):
    """The row a memory create resolved to and what happened to it.

    ``unchanged_duplicate``: an exact active duplicate (same owner, partition, scope, agent, kind, content and
    expiry; for archival also the same embedding model) already existed, and the create resolved to that row.
    """

    memory: MemoryData
    outcome: MemoryCreateOutcome


SHORTHAND_MEMORY_PREFIX = "Shorthand:"


class ShorthandMemoryError(ValueError):
    """A memory write broke the shorthand row contract; ``operation_index`` locates it within a batch."""

    def __init__(self, message: str, *, operation_index: int | None = None) -> None:
        super().__init__(message)
        self.operation_index = operation_index


def shorthand_terms(content: str) -> tuple[frozenset[str], str] | None:
    """Return a ``Shorthand:`` row's case-folded names and meaning, or None for any other memory."""
    if not content.startswith(SHORTHAND_MEMORY_PREFIX):
        return None
    names, separator, meaning = content[len(SHORTHAND_MEMORY_PREFIX) :].partition(" = ")
    terms = frozenset(name.strip().strip("'\"").casefold() for name in names.split(",") if name.strip().strip("'\""))
    canonical_meaning = " ".join(meaning.split()).rstrip(".").casefold()
    if not separator or not terms or not canonical_meaning:
        raise ShorthandMemoryError(
            "shorthand memory must use 'Shorthand: <term>[, <alias>...] = <canonical meaning> (<brief context>)'"
        )
    return terms, canonical_meaning


def validate_memory_reviewed_version(
    action: Literal["add", "update", "delete"], expected_updated_at: datetime | None
) -> None:
    """Destructive batch writes identify the exact reviewed row version; adds have no prior version."""
    if action == "add":
        if expected_updated_at is not None:
            raise ValueError("add memory operation must not include expected_updated_at")
    elif not isinstance(expected_updated_at, datetime) or expected_updated_at.utcoffset() is None:
        raise ValueError("update and delete require the reviewed memory's timezone-aware expected_updated_at")


class MemoryMutationData(BaseModel):
    """Validated memory write operation for database batch application."""

    action: Literal["add", "update", "delete"]
    id: str | None = None
    expected_updated_at: datetime | None = Field(default=None, strict=True)
    scope: Literal["user", "agent"] = "user"
    agent_id: str | None = None
    kind: Literal["core", "archival"] | None = None
    content: str | None = None
    source_conversation_id: str | None = None
    valid_until: datetime | None = None
    set_valid_until: bool = False
    # Final-state archival embedding and its exact model (both None for core
    # rows, which are never searched, and for deletes). Populated by the memory
    # service before the write so provenance and vector land in one transaction.
    content_embedding: list[float] | None = None
    content_embedding_model: str | None = None

    @model_validator(mode="after")
    def validate_reviewed_version(self) -> Self:
        validate_memory_reviewed_version(self.action, self.expected_updated_at)
        return self


class RejectedMemoryOperation(BaseModel):
    """A batch operation left out because it broke the shorthand row contract."""

    operation_index: int
    reason: str


class MemoryBatchResult(BaseModel):
    """The rows a memory batch wrote, in operation order, and the operations it left out."""

    rows: list[MemoryData]
    rejected: list[RejectedMemoryOperation]


class WikiPageData(BaseModel):
    """Full user-owned wiki page content."""

    owner_user_id: str
    scope_partition_key: str | None = None
    path: str
    content: str
    created_at: datetime
    updated_at: datetime


WikiPageMoveStatus = Literal["moved", "not_found", "conflict", "collision"]
WikiPageWriteStatus = Literal["saved", "not_found", "conflict", "exists"]
WikiPageDeleteStatus = Literal["deleted", "not_found", "conflict"]
WikiPageVersionOp = Literal["deleted", "replaced", "edited"]
WikiPageHistoryOp = Literal["replaced", "edited"]
WikiPageRestoreStatus = Literal["restored", "version_not_found", "not_found", "conflict", "exists"]


class WikiPageVersionSummaryData(BaseModel):
    """Metadata of one recorded prior version of a personal wiki page."""

    id: str
    path: str
    op: WikiPageVersionOp
    size_chars: int
    created_at: datetime
    updated_at: datetime
    recorded_at: datetime
    agent_id: str | None


class WikiPageVersionData(WikiPageVersionSummaryData):
    """One recorded prior version of a personal wiki page, with its content."""

    content: str


class WikiPageSummaryData(BaseModel):
    """Lightweight wiki page metadata used for prompt maps and listings."""

    owner_user_id: str
    scope_partition_key: str | None = None
    path: str
    size_chars: int
    created_at: datetime
    updated_at: datetime


class WikiDirectorySummaryData(BaseModel):
    """Top-level wiki directory metadata used for compact prompt maps."""

    name: str
    page_count: int


class WikiDirectoryTreeEntryData(BaseModel):
    """Immediate child directory in the user-owned wiki tree."""

    model_config = ConfigDict(extra="forbid")

    kind: Literal["directory"] = "directory"
    path: str
    page_count: int


class WikiPageTreeEntryData(BaseModel):
    """Immediate child page in the user-owned wiki tree."""

    model_config = ConfigDict(extra="forbid")

    kind: Literal["page"] = "page"
    path: str
    size_chars: int
    created_at: datetime
    updated_at: datetime


WikiTreeEntryData = Annotated[
    WikiDirectoryTreeEntryData | WikiPageTreeEntryData,
    Field(discriminator="kind"),
]


class ArtifactDraftData(BaseModel):
    """A delegated execution's unpublished artifact; user-facing reads never return it."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    owner_call_id: str
    # The agent call that may present (publish) the draft; None when that is the conversation root.
    publisher_call_id: str | None
    # Presenting a draft revision updates this published artifact in place.
    of_artifact_id: str | None = None
    base_content_hash: str | None = None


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
    draft: ArtifactDraftData | None = None


ArtifactReviewMarkerProjector: TypeAlias = Callable[
    [ArtifactData, ConversationMarkerData | None],
    ConversationMarkerData | None,
]


@dataclass(frozen=True, slots=True)
class ArtifactReviewMarkerProjection:
    artifact_type: str
    catalog_updated_at: datetime
    review_resolves_on: frozenset[str]
    projector: ArtifactReviewMarkerProjector | None


@dataclass(frozen=True, slots=True)
class InternalArtifactPersistenceProjection:
    artifact_type: str
    catalog_updated_at: None = None
    projector: None = None


@dataclass(frozen=True, slots=True)
class ApprovalArtifactPersistenceProjection:
    artifact_type: str
    catalog_updated_at: None = None
    projector: None = None


@dataclass(frozen=True, slots=True)
class PendingApprovalPosition:
    """Keyset position in the pending-approval order: escalated first, then newest request, then id (all descending)."""

    escalated: bool
    timestamp: datetime
    id: str


@dataclass(frozen=True, slots=True)
class PendingApprovalArtifactPage:
    """Pending approval artifacts in ``PendingApprovalPosition`` order, with the totals of every match."""

    artifacts: list["ArtifactData"]
    total: int
    expired: int


ArtifactPersistenceProjection: TypeAlias = (
    ArtifactReviewMarkerProjection | InternalArtifactPersistenceProjection | ApprovalArtifactPersistenceProjection
)
