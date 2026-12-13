"""Durable advisory comparisons, separate from human selections and promotion verdicts."""

from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StrictBool, field_validator, model_validator


class AgentLabComparisonRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    consent_to_model_calls: StrictBool

    @field_validator("consent_to_model_calls")
    @classmethod
    def explicit_consent(cls, value: bool) -> bool:
        if value is not True:
            raise ValueError("Explicit consent to two model calls is required")
        return value


class AgentLabComparisonSide(BaseModel):
    model_config = ConfigDict(extra="forbid")

    candidate_order: list[str]
    status: Literal["pending", "running", "completed"] = "pending"
    winner_candidate_id: str | None = None
    reason: str | None = None
    response_model: str | None = None


class AgentLabComparisonReceipt(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    idempotency_key: UUID
    session_id: str
    message_id: str
    requested_by_user_id: str
    created_at: str
    status: Literal["pending", "completed", "failed"] = "pending"
    input_sha256: str
    candidate_input_sha256: dict[str, str]
    response_ids: dict[str, str]
    rubric_version: str
    rubric_sha256: str
    model_id: str | None = None
    reasoning: dict
    sides: list[AgentLabComparisonSide] = Field(min_length=2, max_length=2)
    winner_candidate_id: str | None = None
    outcome: Literal["agreement", "disagreement", "tie", "failed"] | None = None
    reason: str | None = None
    error_type: str | None = None

    @model_validator(mode="after")
    def consistent_outcome(self) -> "AgentLabComparisonReceipt":
        identities = set(self.response_ids)
        if identities != set(self.candidate_input_sha256) or not 2 <= len(identities) <= 6:
            raise ValueError("Comparison candidate evidence is inconsistent")
        if any(
            len(side.candidate_order) != len(identities) or set(side.candidate_order) != identities
            for side in self.sides
        ):
            raise ValueError("Comparison orders must cover every candidate once")
        if any(
            first == second
            for first, second in zip(self.sides[0].candidate_order, self.sides[1].candidate_order, strict=True)
        ):
            raise ValueError("Every comparison answer must change position")
        winners = [side.winner_candidate_id for side in self.sides]
        if self.status == "completed":
            if any(side.status != "completed" for side in self.sides):
                raise ValueError("Both comparison orders must complete")
            if self.outcome == "agreement":
                if self.winner_candidate_id is None or winners != [self.winner_candidate_id] * 2:
                    raise ValueError("Comparison recommendation requires agreement")
            elif self.outcome == "tie":
                if winners != [None, None] or self.winner_candidate_id is not None:
                    raise ValueError("Comparison tie must not select a winner")
            elif self.outcome != "disagreement" or winners[0] == winners[1] or self.winner_candidate_id is not None:
                raise ValueError("Comparison disagreement must not select a winner")
        elif self.winner_candidate_id is not None:
            raise ValueError("Incomplete comparisons cannot recommend a response")
        return self


class AgentLabComparisonList(BaseModel):
    receipts: list[AgentLabComparisonReceipt]
    next_before_seq: int | None = Field(description="Pass as before_seq for the next older page; null on the last.")
    has_more: bool = Field(description="Whether an older page exists; equal to next_before_seq being non-null.")


class AgentLabComparisonVerdict(BaseModel):
    model_config = ConfigDict(extra="forbid")

    winner: str | None
    reason: str = Field(min_length=1, max_length=2000)
