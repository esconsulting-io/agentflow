"""Authored configuration saved with an evaluation and its safe public summary."""

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from framework.llm.model_registry import ReasoningConfig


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

    def summary(self) -> EvaluationConfigurationSummary:
        return EvaluationConfigurationSummary.model_validate(self.model_dump(exclude={"definition"}))
