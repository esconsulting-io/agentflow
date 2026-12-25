"""Server-owned source accepted for one ephemeral skill comparison; never a catalog grant."""

from datetime import datetime
from decimal import Decimal
from hashlib import sha256
import json
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictStr, model_validator

from agentflow_core.models.proposed_setup import ProposedSetup
from agentflow_core.skills.draft import SkillDraftContent


def skill_definition_sha256(definition: SkillDraftContent) -> str:
    return sha256(
        json.dumps(
            definition.model_dump(mode="json"), sort_keys=True, separators=(",", ":"), ensure_ascii=False
        ).encode()
    ).hexdigest()


class SkillPreviewDefinition(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    draft_id: StrictStr = Field(min_length=1, max_length=255)
    agent_id: StrictStr = Field(min_length=1, max_length=255)
    content_sha256: StrictStr = Field(pattern=r"^[a-f0-9]{64}$")
    definition: SkillDraftContent

    @model_validator(mode="after")
    def exact_source(self) -> "SkillPreviewDefinition":
        if self.content_sha256 != skill_definition_sha256(self.definition):
            raise ValueError("Skill preview definition differs from its accepted source")
        return self

    def proposed_setup(self) -> ProposedSetup:
        return ProposedSetup(agent_id=self.agent_id, unsaved_skills=[self.definition])


class SkillPreviewCase(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    prompt: StrictStr = Field(min_length=1, max_length=8000)
    expected_answer: StrictStr = Field(min_length=1, max_length=8000)
    should_trigger: StrictBool = True

    @model_validator(mode="after")
    def exact_text(self) -> "SkillPreviewCase":
        if self.prompt != self.prompt.strip() or self.expected_answer != self.expected_answer.strip():
            raise ValueError("Preview text cannot include surrounding whitespace")
        return self


class SkillPreviewRun(BaseModel):
    """Private, server-accepted inputs saved with the ordinary evaluation run."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    request_id: UUID
    draft_conversation_id: StrictStr
    actor_user_id: StrictStr
    source: SkillPreviewDefinition
    cases: list[SkillPreviewCase] = Field(min_length=1, max_length=3)
    max_cost_usd: Decimal = Field(gt=0, le=10, max_digits=10, decimal_places=8)


class SkillPreviewResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    case_position: int
    candidate_position: Literal[0, 1]
    status: str
    answer_preview: str | None = None
    triggered: bool | None = None
    should_trigger: bool
    trigger_matches: bool | None = None
    quality_verdict: Literal["pass", "fail"] | None = None
    error: str | None = None


class SkillPreviewReceipt(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal["skill_draft_preview"] = "skill_draft_preview"
    request_id: UUID
    draft_id: str
    draft_conversation_id: str
    actor_user_id: str
    source_sha256: str
    request_sha256: str
    run_id: str
    status: Literal["queued", "running", "completed", "failed", "cancelled"]
    max_cost_usd: Decimal
    started_at: datetime
    superseded: bool = False
    results: list[SkillPreviewResult] = Field(default_factory=list, max_length=6)
