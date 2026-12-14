"""Server-owned rollback scope for an explicitly applied Lab configuration."""

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, JsonValue

from framework.knowledge.retrieval_mode import RetrievalMode
from framework.models.evaluation_lab import SourceChangeEvidence
from framework.models.memory_policy import MemoryPolicy


class RetainedSourceSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    llm_config: dict[str, JsonValue]
    memory_policy: MemoryPolicy
    retrieval_mode: RetrievalMode
    max_turns: int = Field(ge=1)
    voice: str
    style: str
    verbosity: str


class RetainedSourcePromptBlock(BaseModel):
    model_config = ConfigDict(extra="forbid")

    block_id: str
    body: str | None
    description: str
    message: Literal["system", "user"]
    type: Literal["static", "dynamic"]
    mode: Literal["cached", "real_time"]
    scope: Literal["conversation", "turn"]
    tags: list[str]
    order: int | None
    ttl: int | None
    owner_scope: dict[str, str] | None = None
    available: bool = True


class RetainedResourceAssignment(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    assignment_source: Literal["system_default", "user"]


class RetainedToolAssignment(RetainedResourceAssignment):
    config: dict[str, JsonValue]


class RetainedAssignmentRows(BaseModel):
    """Active assignment rows with their provenance and, for tools, their per-agent configuration."""

    model_config = ConfigDict(extra="forbid")

    tools: list[RetainedToolAssignment]
    skills: list[RetainedResourceAssignment]
    artifacts: list[RetainedResourceAssignment]


class RetainedGuardrailInstance(BaseModel):
    """An active guardrail instance's identity and the settings an agent's guardrail route edits."""

    model_config = ConfigDict(extra="forbid")

    id: str
    guardrail_id: str
    policy: str | None
    model: str | None
    config: dict[str, JsonValue]
    replacement_message: str
    cadence: str
    check_every_n_messages: int
    on_violation: str


class RetainedSourceConfiguration(BaseModel):
    model_config = ConfigDict(extra="forbid")

    settings: RetainedSourceSettings
    tool_ids: list[str]
    knowledge_base_ids: list[str]
    skill_ids: list[str]
    artifact_ids: list[str]
    block_ids: list[str]
    # Only agent-owned definitions are restored. Shared definitions continue under their current owner.
    owned_prompt_blocks: list[RetainedSourcePromptBlock]
    prompt_configuration_source: Literal["system_default", "tenant_custom", "user_override"]
    system_overridden_fields: list[str] | None
    execution_role: Literal["agent", "sub_agent"]
    # None on changes retained before assignment provenance was recorded; their rollback restores IDs only.
    assignment_rows: RetainedAssignmentRows | None = None
    # None on changes retained before guardrail instances were recorded; their rollback leaves guardrails as they are.
    guardrails: list[RetainedGuardrailInstance] | None = None


class AgentLabSourceChangeReceipt(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    agent_id: str
    request_id: UUID
    origin: Literal["agent_lab", "evaluation_run"] = Field(
        description="What selected the change. For evaluation_run, session_id is the run ID, candidate_id is "
        "'position:<applied candidate position>' and message_id is 'evaluation_run'."
    )
    session_id: str
    candidate_id: str
    message_id: str
    before_revision: int
    after_revision: int
    before_fingerprint: str
    after_fingerprint: str
    created_at: datetime
    rolled_back_at: datetime | None
    rollback_revision: int | None
    validation_run_id: str
    validation_candidate_position: int = Field(ge=0)
    validation_question_count: int = Field(ge=1)
    validation_trials_per_question: int = Field(ge=1, le=5)


class AgentLabSourceApplyIntent(BaseModel):
    model_config = ConfigDict(extra="forbid")

    request_id: UUID
    expected_revision: int = Field(ge=1)
    request_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    role: Literal["agent", "sub_agent"]
    evidence: SourceChangeEvidence
