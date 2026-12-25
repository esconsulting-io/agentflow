"""Request and promotion contracts for Agent Lab."""

from __future__ import annotations

from typing import Literal
import uuid

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from agentflow_core.app.agent_lab_sessions import AgentLabStoredMessageResponse
from agentflow_core.app.api_errors import ApiError
from agentflow_core.app.endpoints.shared import AgentRuntimeOverrides
from agentflow_core.error_codes import ErrorCode
from agentflow_core.evals.agent_lab_source_change import AgentLabSourceChangeReceipt
from agentflow_core.llm.model_registry import JsonSchemaModelId
from agentflow_core.models.agent_lab_recommendations import AgentLabFeedback, AgentLabProposal
from agentflow_core.utils.json_types import JsonObject
from agentflow_core.utils.validation import require_exact_str

AGENT_LAB_PROMPT_MAX_CHARS = 20000
AGENT_LAB_SESSION_MESSAGE_PART_LIMIT = 100


class AgentLabSeedAudit(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source_conversation_id: str
    source_assistant_part_id: str
    source_user_part_id: str
    source_agent_id: str
    source_runtime_defaults: AgentRuntimeOverrides | None = None
    history_turn_count: int = Field(
        default=0, ge=0, description="Visible source turns replayed as history before the seeded question."
    )


class AgentLabRecommendationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    analyst_model_id: JsonSchemaModelId | None = None

    feedback: AgentLabFeedback = Field(default_factory=AgentLabFeedback)


class AgentLabProposalUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    proposal: AgentLabProposal
    revision: int = Field(ge=0)


class AgentLabProposalApprovalRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    revision: int = Field(ge=0, description="The proposal revision the caller reviewed.")


class AgentLabPromotionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, min_length=1, max_length=255)
    description: str = Field(default="", max_length=2000)
    evaluation_run_id: str | None = Field(default=None, min_length=1, max_length=255)
    candidate_position: int | None = Field(default=None, strict=True, ge=0)
    destination: Literal["fork", "source"] = "fork"
    request_id: uuid.UUID | None = None
    expected_source_revision: int | None = Field(default=None, strict=True, ge=1)

    @model_validator(mode="after")
    def evaluated_selection(self) -> AgentLabPromotionRequest:
        if (self.evaluation_run_id is None) != (self.candidate_position is None):
            raise ValueError("Select both the evaluation run and configuration position")
        if self.destination == "source":
            if self.evaluation_run_id is None or self.request_id is None or self.expected_source_revision is None:
                raise ValueError(
                    "Source apply requires held-out validation, a request identity and the reviewed source version"
                )
            if {"name", "description"} & self.model_fields_set:
                raise ValueError("Source apply preserves the existing agent name and description")
        elif self.name is None:
            raise ValueError("A fork requires an agent name")
        elif self.request_id is not None or self.expected_source_revision is not None:
            raise ValueError("Source version and request identity are only accepted for source apply")
        return self

    @field_validator("name")
    @classmethod
    def validate_name(cls, value: str | None) -> str | None:
        return require_exact_str(value, "name", max_chars=255) if value is not None else None


class AgentLabPromotedAgent(BaseModel):
    model_config = ConfigDict(extra="forbid")

    agent_id: str
    name: str
    description: str
    source_change: AgentLabSourceChangeReceipt | None = None
    initial_configuration_fingerprint: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    validation_run_id: str | None = None
    validation_candidate_position: int | None = Field(default=None, ge=0)
    validation_question_count: int | None = Field(default=None, ge=1)
    validation_trials_per_question: int | None = Field(default=None, strict=True, ge=1, le=5)


class AgentLabCreatedAgent(AgentLabPromotedAgent):
    candidate_id: str


class AgentLabUpdateCandidateOverridesRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    runtime_overrides: AgentRuntimeOverrides | None

    @model_validator(mode="after")
    def validate_runtime_overrides(self) -> AgentLabUpdateCandidateOverridesRequest:
        if self.runtime_overrides is not None and not self.runtime_overrides.model_dump(exclude_none=True):
            raise ValueError("runtime_overrides must be null or include at least one override")
        return self


class AgentLabUpdateMessageResponseRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    message_id: str
    recommended: bool | None = None
    recommended_reason: str | None = Field(default=None, max_length=2000)

    @field_validator("message_id")
    @classmethod
    def validate_message_id(cls, value: str) -> str:
        return require_exact_str(value, "message_id")

    @field_validator("recommended_reason")
    @classmethod
    def validate_recommended_reason(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return require_exact_str(value, "recommended_reason", max_chars=2000)


class AgentLabRetryMessageResponseRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_message_id: str

    @field_validator("expected_message_id")
    @classmethod
    def validate_message_id(cls, value: str) -> str:
        return require_exact_str(value, "expected_message_id")


class AgentLabUpdateMessageResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    response: AgentLabStoredMessageResponse


def require_recommendation_seed(payload: JsonObject) -> AgentLabSeedAudit:
    if "source_seed" not in payload:
        raise ApiError(
            409,
            ErrorCode.AGENT_LAB_SEED_REQUIRED,
            "This recommendation has no source response; create a seeded Lab session",
        )
    try:
        return AgentLabSeedAudit.model_validate(payload["source_seed"])
    except ValidationError as exc:
        raise ApiError(
            409,
            ErrorCode.AGENT_LAB_SOURCE_RESPONSE_UNAVAILABLE,
            "The retained source response is invalid; create a new seeded Lab session",
        ) from exc
