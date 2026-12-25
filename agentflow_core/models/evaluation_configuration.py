"""Authored configuration saved with an evaluation and its safe public summary."""

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from agentflow_core.llm.reasoning import ReasoningConfig
from agentflow_core.models.skill_preview import SkillPreviewRun


class EvaluationConfigurationCounts(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    tools: int = Field(ge=0)
    prompt_blocks: int = Field(ge=0)
    skills: int = Field(ge=0)
    artifacts: int = Field(ge=0)
    knowledge_bases: int = Field(ge=0)
    sub_agents: int = Field(ge=0)
    guardrails: int = Field(ge=0)


class EvaluationConfigurationSummary(BaseModel):
    model_config = ConfigDict(extra="forbid")

    version: Literal[1] = 1
    agent_id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    captured_at: datetime
    fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    model_id: str | None
    reasoning: ReasoningConfig
    counts: EvaluationConfigurationCounts
    baseline_run_id: str | None = None
    purpose: Literal["comparison", "validation"] | None = None
    source_run_id: str | None = None
    source_candidate_position: int | None = Field(default=None, strict=True, ge=0)


class EvaluationAgentConfiguration(EvaluationConfigurationSummary):
    """Server-only source definition. Public responses deliberately omit it."""

    definition: dict[str, Any]
    skill_preview: SkillPreviewRun | None = None
    promotion_session_id: str | None = None
    promotion_receipt_id: str | None = None
    promotion_request_id: str | None = None
    promotion_judge_contract_sha256: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")

    def summary(self) -> EvaluationConfigurationSummary:
        return EvaluationConfigurationSummary.model_validate(
            self.model_dump(include=set(EvaluationConfigurationSummary.model_fields))
        )
