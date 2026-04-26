"""Pydantic v2 response models for the AgentFlow SDK.

Every model accepts unknown fields (`extra="allow"`) so the SDK doesn't break
when the server adds new attributes; users can always reach the raw payload via
`Model.model_extra`.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from pydantic import AliasChoices, BaseModel, ConfigDict, Field


class _Base(BaseModel):
    model_config = ConfigDict(extra="allow", populate_by_name=True)


# Agents -----------------------------------------------------------------------


class Agent(_Base):
    id: str
    name: str
    description: str | None = None
    system_prompt: str | None = None
    icon: str | None = None
    icon_type: str | None = None
    implementation_type: str | None = None
    enable_planning: bool = False
    enable_reflection: bool = False
    llm_config: dict[str, Any] = Field(default_factory=dict)
    knowledge_bases: list[dict[str, Any]] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)


class SubAgent(_Base):
    id: str
    name: str
    parent_agent_id: str | None = None
    description: str | None = None
    system_prompt: str | None = None
    icon: str | None = None
    enable_planning: bool = False
    enable_reflection: bool = False
    llm_config: dict[str, Any] = Field(default_factory=dict)


# Tools ------------------------------------------------------------------------


class Tool(_Base):
    id: str
    name: str
    agent_id: str | None = None
    description: str | None = None
    label: str | None = None
    function_code: str | None = None
    parameters: dict[str, Any] = Field(default_factory=dict)
    examples: list[dict[str, Any]] = Field(default_factory=list)
    tags: list[str] = Field(default_factory=list)
    group: str | None = None
    icon: str | None = None
    icon_type: str | None = None
    icon_color: str | None = None
    requires_approval: bool | None = None


class ToolDryRunResult(_Base):
    success: bool
    result: Any = None


# Knowledge bases --------------------------------------------------------------


class KnowledgeBase(_Base):
    id: str
    name: str
    description: str | None = None
    tags: list[str] = Field(default_factory=list)
    group: str | None = None
    icon: str | None = None
    icon_color: str | None = None
    chunk_size: int | None = None
    overlap_percentage: float | None = None
    chunking_strategy: str | None = None
    vector_db_type: str | None = None
    file_count: int = 0
    chunk_count: int = 0
    document_count: int = 0
    is_public: bool | None = None
    tenant_id: str | None = None
    created_by_user_id: str | None = None
    created_at: str | None = None
    updated_at: str | None = None
    agents_using: list[str] = Field(default_factory=list)


class KBChunk(_Base):
    """Search hit. The relevance score lives under `metadata['score']`."""

    id: str
    content: str
    source_file: str | None = None
    chunk_index: int = 0
    char_count: int = 0
    word_count: int = 0
    metadata: dict[str, Any] = Field(default_factory=dict)


class KBSearchResponse(_Base):
    documents: list[KBChunk] = Field(default_factory=list)
    total_results: int = 0
    search_metadata: dict[str, Any] = Field(default_factory=dict)


# Conversations ----------------------------------------------------------------


class Message(_Base):
    id: str = Field(validation_alias=AliasChoices("id", "message_id", "part_id"))
    conversation_id: str | None = None
    role: str
    content: str
    tool_calls: list[dict[str, Any]] | None = None
    timestamp: datetime | None = Field(default=None, validation_alias=AliasChoices("timestamp", "created_at"))


class ConversationInfo(_Base):
    """Server-side metadata for a conversation."""

    id: str = Field(validation_alias=AliasChoices("id", "conversation_id"))
    agent_id: str | None = None
    title: str | None = None
    message_count: int = 0
    created_at: datetime | None = None
    updated_at: datetime | None = None
    is_active: bool = True


class ConversationDetail(ConversationInfo):
    """`ConversationInfo` plus the full message history."""

    messages: list[Message] = Field(default_factory=list)


class ConversationListPage(_Base):
    conversations: list[ConversationInfo] = Field(default_factory=list)
    total: int = 0
    limit: int = 0
    offset: int = 0


# Approvals --------------------------------------------------------------------


class ApprovalRequest(_Base):
    id: str
    tool_id: str
    tool_name: str
    arguments: dict[str, Any] = Field(default_factory=dict)
    description: str | None = None
    conversation_id: str | None = None
    user_id: str | None = None
    agent_name: str | None = None
    call_id: str | None = None
    session_id: str | None = None
    timestamp: datetime | None = None
    timeout_seconds: int | None = None
    expires_at: datetime | None = None
    allowed_approvers: list[str] | None = None
    require_reason: bool = True


class ApprovalListPage(_Base):
    approvals: list[ApprovalRequest] = Field(default_factory=list)
    total: int = 0
    pending: int = 0
    expired: int = 0
    page: int = 1
    page_size: int = 20


# Artifacts --------------------------------------------------------------------


class Artifact(_Base):
    id: str
    conversation_id: str | None = None
    artifact_type: str | None = None
    content: Any = None
    state: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime | None = None
    updated_at: datetime | None = None


# Batches ----------------------------------------------------------------------


class BatchJob(_Base):
    """Server response for batch submit (`OperationJobResponse`) and status (`JobStatusResponse`).

    `total_items` only appears on submit; `progress` and the timestamps only on
    status. The two share `id` and `status`.
    """

    id: str
    status: str
    total_items: int | None = None
    progress: dict[str, Any] | None = None
    created_by_user_id: str | None = None
    created_at: datetime | None = None
    started_at: datetime | None = None
    completed_at: datetime | None = None
    error: str | None = None
    metadata: dict[str, Any] | None = None


class BatchOutput(_Base):
    id: str
    status: str
    results: list[dict[str, Any]] = Field(default_factory=list)
    offset: int = 0
    limit: int = 0


class CompletionRunResult(_Base):
    operation: str | None = None
    items: list[dict[str, Any]] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)


# Attachments ------------------------------------------------------------------


class Attachment(_Base):
    id: str = Field(validation_alias=AliasChoices("id", "file_id"))
    filename: str = Field(validation_alias=AliasChoices("filename", "original_name"))
    file_type: str | None = None
    size: int = Field(default=0, validation_alias=AliasChoices("size", "file_size"))
    estimated_tokens: int | None = None
    summary: str | None = None
    uploaded_at: datetime | None = Field(default=None, validation_alias=AliasChoices("uploaded_at", "created_at"))


class AttachmentListPage(_Base):
    attachments: list[Attachment] = Field(default_factory=list)
    total_count: int = 0


# Cancellations ----------------------------------------------------------------


class CancellationResult(_Base):
    success: bool
    cancelled_calls: list[str] = Field(default_factory=list)
    message: str | None = None


# Models -----------------------------------------------------------------------


class ModelInfo(_Base):
    """An entry from `GET /models`. Context window lives in `capabilities`."""

    id: str
    name: str | None = None
    provider: str | None = None
    description: str | None = None
    capabilities: dict[str, Any] = Field(default_factory=dict)
    available: bool = True


# System -----------------------------------------------------------------------


class HealthStatus(_Base):
    status: str
    version: str | None = None
    timestamp: str | None = None
    checks: dict[str, str] | None = None


# Run results ------------------------------------------------------------------


class RunResult(_Base):
    """Single-turn agent run result, returned by `client.agents.run(...)` and
    `Conversation.send(...)`.

    `events` is the typed event stream collected during the run (drained from
    SSE). `text` is the aggregated visible assistant response. `reasoning_summary`
    is aggregated separately so clients can render reasoning without mixing it
    into visible answer text. `tool_calls` summarizes the tools the agent invoked.
    `structured` is populated when the call passed a `response_model` and the SDK
    successfully parsed the response.
    """

    text: str = ""
    agent_id: str | None = None
    conversation_id: str | None = None
    message_id: str | None = None
    final_response: Any = None
    reasoning_summary: str | None = None
    tool_calls: list[dict[str, Any]] = Field(default_factory=list)
    events: list[Any] = Field(default_factory=list, repr=False)
    structured: Any = None


__all__ = [
    "Agent",
    "SubAgent",
    "Tool",
    "ToolDryRunResult",
    "KnowledgeBase",
    "KBChunk",
    "KBSearchResponse",
    "Message",
    "ConversationInfo",
    "ConversationDetail",
    "ConversationListPage",
    "ApprovalRequest",
    "ApprovalListPage",
    "Artifact",
    "BatchJob",
    "BatchOutput",
    "CompletionRunResult",
    "Attachment",
    "AttachmentListPage",
    "CancellationResult",
    "ModelInfo",
    "HealthStatus",
    "RunResult",
]
