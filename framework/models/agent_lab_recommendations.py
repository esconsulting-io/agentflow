"""Typed contracts for Agent Lab's optional automatic recommendations."""

from __future__ import annotations

from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from framework.llm.reasoning import ReasoningConfig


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


AGENT_LAB_CHANGE_PATHS = tuple(path.value for path in AgentLabChangePath)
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


def _prompt_block_value(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError("prompt block changes must contain objects")
    return {key: item for key, item in value.items() if item is not None}


def _reasoning_value(value: Any) -> dict[str, Any]:
    return ReasoningConfig.model_validate(value).model_dump(mode="json", exclude_none=True)


class AgentLabEffectiveConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    runtime_overrides: dict[str, Any] = Field(default_factory=dict, max_length=16)
    selected_tools: list[str] | None = Field(default=None, max_length=100)
    skills: list[str] | None = Field(default=None, max_length=100)
    artifacts: list[str] | None = Field(default=None, max_length=100)
    prompt_blocks: list[dict[str, Any]] | None = Field(default=None, max_length=50)
    prompt_block_removals: list[str] | None = Field(default=None, max_length=100)

    @field_validator("prompt_blocks")
    @classmethod
    def canonicalize_prompt_blocks(cls, value: list[dict[str, Any]] | None) -> list[dict[str, Any]] | None:
        if value is None:
            return None
        return [_prompt_block_value(block) for block in value]

    @field_validator("prompt_block_removals")
    @classmethod
    def validate_prompt_block_removals(cls, value: list[str] | None) -> list[str] | None:
        if value is None:
            return None
        if len(value) != len(set(value)):
            raise ValueError("prompt block removals must be unique")
        return value


class AgentLabProposal(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1, max_length=64)
    title: str = Field(min_length=1, max_length=160)
    hypothesis: str = Field(min_length=1, max_length=4000)
    changes: list[AgentLabConfigChange] = Field(min_length=1, max_length=20)
    effective_config: AgentLabEffectiveConfig
    expected_tradeoffs: str = Field(min_length=1, max_length=2000)

    @model_validator(mode="after")
    def validate_change_paths(self) -> AgentLabProposal:
        # A reasoning value is held as its ``ReasoningConfig`` payload without unset fields, so a client that
        # spells the unset fields as null still matches the effective config.
        runtime_overrides = self.effective_config.runtime_overrides
        if runtime_overrides.get("reasoning") is not None:
            runtime_overrides["reasoning"] = _reasoning_value(runtime_overrides["reasoning"])
        for change in self.changes:
            if change.path == AgentLabChangePath.REASONING:
                change.value = _reasoning_value(change.value)
        if len({change.path for change in self.changes}) != len(self.changes):
            raise ValueError("each proposal change path must be unique")
        configured_paths = set(self.effective_config.runtime_overrides)
        configured_paths.update(
            path.value
            for path in (
                AgentLabChangePath.SELECTED_TOOLS,
                AgentLabChangePath.SKILLS,
                AgentLabChangePath.ARTIFACTS,
                AgentLabChangePath.PROMPT_BLOCKS,
                AgentLabChangePath.PROMPT_BLOCK_REMOVALS,
            )
            if getattr(self.effective_config, path.value) is not None
        )
        missing_paths = [change.path.value for change in self.changes if change.path.value not in configured_paths]
        if missing_paths:
            raise ValueError(f"proposal changes missing from effective_config: {missing_paths}")
        for change in self.changes:
            if change.path == AgentLabChangePath.PROMPT_BLOCKS and isinstance(change.value, list):
                change.value = [_prompt_block_value(block) for block in change.value]
            if change.path.value in self.effective_config.runtime_overrides:
                effective_value = self.effective_config.runtime_overrides[change.path.value]
            else:
                effective_value = getattr(self.effective_config, change.path.value, None)
            if change.value != effective_value:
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
