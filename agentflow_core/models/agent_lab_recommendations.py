"""Typed contracts for Agent Lab's optional automatic recommendations."""

from __future__ import annotations

from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from agentflow_core.llm.reasoning import ReasoningConfig
from agentflow_core.models.candidate_config_overrides import (
    CandidateConfigOverrides,
    ResourceChanges,
    prompt_block_value,
)


class AgentLabChangePath(StrEnum):
    MODEL = "model"
    REASONING = "reasoning"
    TEMPERATURE = "temperature"
    TOP_P = "top_p"
    FREQUENCY_PENALTY = "frequency_penalty"
    PRESENCE_PENALTY = "presence_penalty"
    MAX_TOKENS = "max_tokens"
    RESPONSE_FORMAT = "response_format"
    SELECTED_TOOLS = "selected_tools"
    SKILLS = "skills"
    ARTIFACTS = "artifacts"
    PROMPT_BLOCKS = "prompt_blocks"
    PROMPT_BLOCK_REMOVALS = "prompt_block_removals"
    RESOURCE_CHANGES = "resource_changes"


# The paths the recommendation analyst may change; a person adds resource changes while editing a proposal.
AGENT_LAB_CHANGE_PATHS = tuple(path.value for path in AgentLabChangePath if path != AgentLabChangePath.RESOURCE_CHANGES)
MAX_AGENT_LAB_PROPOSAL_CHARS = 50_000


class AgentLabFeedback(BaseModel):
    model_config = ConfigDict(extra="forbid")

    text: str | None = Field(default=None, max_length=4000)


class AgentLabEvidenceMessage(BaseModel):
    model_config = ConfigDict(extra="forbid")

    role: Literal["user", "assistant", "tool", "system"]
    content: str = Field(max_length=100_000)
    part_id: str = Field(max_length=128)
    focus: Literal["user", "assistant"] | None = None


class AgentLabEvidenceSnapshot(BaseModel):
    """Bounded, redacted evidence supplied to the hidden analyst.

    This is deliberately separate from public batch metadata. It contains the
    source agent configuration, full observable transcript, and the canonical
    execution trace. It never includes credentials or data outside the user's
    Agent Lab access boundary.
    """

    model_config = ConfigDict(extra="forbid")

    session_id: str = Field(max_length=128)
    source_conversation_id: str = Field(max_length=128)
    source_agent_id: str = Field(max_length=128)
    source_agent_name: str = Field(max_length=255)
    source_user_part_id: str = Field(max_length=128)
    source_assistant_part_id: str = Field(max_length=128)
    source_assistant_call_id: str | None = Field(default=None, max_length=128)
    current_agent_config: dict[str, Any]
    evaluation_context: dict[str, Any] | None = None
    source_trace: dict[str, Any]
    observed_request_snapshot: dict[str, Any] | None = None
    observed_request_snapshot_status: Literal["available", "unavailable_or_ambiguous"] = "unavailable_or_ambiguous"
    user_feedback: AgentLabFeedback
    messages: list[AgentLabEvidenceMessage]
    available_options: dict[str, Any]

    @model_validator(mode="before")
    @classmethod
    def retained_snapshot_availability(cls, value: Any) -> Any:
        if isinstance(value, dict) and "observed_request_snapshot_status" not in value:
            return {
                **value,
                "observed_request_snapshot_status": "available"
                if value.get("observed_request_snapshot") is not None
                else "unavailable_or_ambiguous",
            }
        return value


class AgentLabChangeExplanation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    path: AgentLabChangePath
    operation: Literal["add", "remove", "replace", "set"]
    rationale: str = Field(min_length=1, max_length=2000)


class AgentLabConfigChange(AgentLabChangeExplanation):
    value: Any


def agent_lab_proposal_title(changes: list[AgentLabConfigChange]) -> str:
    labels = []
    for change in changes:
        labels.append(f"Update {change.path.value.replace('_', ' ')}")
    title = "; ".join(labels)
    return title if len(title) <= 160 else f"Update {len(changes)} configuration settings"


def _reasoning_value(value: Any) -> dict[str, Any]:
    return ReasoningConfig.model_validate(value).model_dump(mode="json", exclude_none=True)


class AgentLabProposal(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1, max_length=64)
    title: str = Field(min_length=1, max_length=160)
    hypothesis: str = Field(min_length=1, max_length=4000)
    changes: list[AgentLabConfigChange] = Field(min_length=1, max_length=20)
    effective_config: CandidateConfigOverrides
    expected_tradeoffs: str = Field(min_length=1, max_length=2000)

    @model_validator(mode="after")
    def validate_change_paths(self) -> AgentLabProposal:
        # A reasoning value is held as its ``ReasoningConfig`` payload without unset fields, so a client that
        # spells the unset fields as null still matches the effective config.
        configured = self.effective_config.change_values()
        for change in self.changes:
            if change.path == AgentLabChangePath.REASONING:
                change.value = _reasoning_value(change.value)
            if change.path == AgentLabChangePath.RESOURCE_CHANGES and isinstance(change.value, dict):
                change.value = ResourceChanges.model_validate(change.value).model_dump(mode="json")
        if len({change.path for change in self.changes}) != len(self.changes):
            raise ValueError("each proposal change path must be unique")
        missing_paths = [change.path.value for change in self.changes if change.path.value not in configured]
        if missing_paths:
            raise ValueError(f"proposal changes missing from effective_config: {missing_paths}")
        for change in self.changes:
            if change.path == AgentLabChangePath.PROMPT_BLOCKS and isinstance(change.value, list):
                change.value = [prompt_block_value(block) for block in change.value]
            if change.value != configured[change.path.value]:
                raise ValueError(f"proposal change value for '{change.path.value}' must match effective_config")
        # Derive headings on read too: persisted analyst titles may promise a capability the changes never enabled.
        self.title = agent_lab_proposal_title(self.changes)
        if len(self.model_dump_json()) > MAX_AGENT_LAB_PROPOSAL_CHARS:
            raise ValueError("Agent Lab recommendation proposal is too large")
        return self


class AgentLabRecommendationProvenance(BaseModel):
    model_config = ConfigDict(extra="forbid")

    model_id: str
    reasoning: ReasoningConfig
    response_model: str | None = None
    max_output_tokens: int | None = Field(default=None, gt=0)
    finish_reason: str | None = None
    prompt_name: str
    prompt_version: str
    prompt_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    evidence_part_id: str | None = None
    requested_by_user_id: str | None = None
    evidence_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    evidence_bytes: int = Field(ge=0, strict=True)
    created_at: str


class AgentLabRecommendationResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    provenance: AgentLabRecommendationProvenance | None = None

    proposals: list[AgentLabProposal] = Field(default_factory=list, max_length=2)

    @model_validator(mode="after")
    def validate_proposals(self) -> AgentLabRecommendationResult:
        proposal_ids = [proposal.id for proposal in self.proposals]
        if len(proposal_ids) != len(set(proposal_ids)):
            raise ValueError("recommendation proposal ids must be unique")
        return self


class AgentLabRecommendationAttempt(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    job_id: str | None = None
    status: Literal["idle", "queued", "processing", "completed", "failed"]
    error: str | None = None
    retry_of_attempt_id: str | None = None
    evidence_part_id: str | None = None
    evidence_sha256: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    evidence_bytes: int | None = Field(default=None, ge=0, strict=True)
    analyst_model_id: str | None = None
    provenance: AgentLabRecommendationProvenance | None = None


class AgentLabStoredProposal(BaseModel):
    model_config = ConfigDict(extra="forbid")

    proposal: AgentLabProposal
    status: Literal["recommended", "edited", "approved", "rejected"] = "recommended"
    revision: int = 0
    approved_candidate_id: str | None = None
    provenance: AgentLabRecommendationProvenance | None = None


class AgentLabAutoState(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mode: Literal["manual", "auto"] = "manual"
    feedback: AgentLabFeedback | None = None
    attempt: AgentLabRecommendationAttempt | None = None
    proposals: list[AgentLabStoredProposal] = Field(default_factory=list, max_length=2)


class AgentLabRecommendationReceipt(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    seq: int
    attempt_id: str
    job_id: str
    result: AgentLabRecommendationResult


class AgentLabRecommendationHistory(BaseModel):
    receipts: list[AgentLabRecommendationReceipt]
    next_before_seq: int | None
