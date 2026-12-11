"""Evaluation judge, budget and rerun request contracts."""

from __future__ import annotations

from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool

from framework.evals.run_requests import EvaluationJudgeCreateRequest
from framework.llm.reasoning import ReasoningConfig
from framework.services.evaluation_run_service import EvaluationBulkKind, EvaluationVerdict


class EvaluationJudgeResponse(BaseModel):
    """The judge model and reasoning every judge attempt of a run dispatches with, reruns included."""

    model_config = ConfigDict(extra="forbid")

    model_id: str
    reasoning: ReasoningConfig


class EvaluationBudgetLimitResponse(BaseModel):
    """A cap and its admission counter.

    ``settled_usd`` is exact charges only. ``held_usd`` is retained holds on calls
    that were admitted and have no exact charge yet, so money may have moved; it
    is never a cost. ``remaining_usd`` is the cap less both. A run cap holds
    nothing: calls in flight can take its settled spend past the cap.
    """

    model_config = ConfigDict(extra="forbid")

    cap_usd: Decimal
    settled_usd: Decimal
    held_usd: Decimal
    remaining_usd: Decimal


class EvaluationRunBudgetResponse(BaseModel):
    """The run cap's live counter; ``limit`` is null (unknown, never zero) while it cannot be read."""

    model_config = ConfigDict(extra="forbid")

    status: Literal["available", "unavailable"]
    unavailable_reason: str | None
    limit: EvaluationBudgetLimitResponse | None


class EvaluationRunPreflightResponse(BaseModel):
    """What a run would dispatch and the enforced limits each provider call is admitted against.

    Slots are agent turns; each can make several provider calls. Without
    ``max_cost_usd`` the run draws on these monthly limits until they deny;
    with it, the run also makes no new candidate calls once its spend reaches it.
    """

    model_config = ConfigDict(extra="forbid")

    candidate_slots: int
    judge_slots: int
    judge: EvaluationJudgeResponse
    max_cost_usd: Decimal | None
    budget_status: Literal["available", "unavailable"]
    budget_unavailable_reason: str | None
    shared_budget: EvaluationBudgetLimitResponse | None
    user_budget: EvaluationBudgetLimitResponse | None


class EvaluationRerunFailedRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    include_unknown: StrictBool = Field(
        default=True,
        description="Also rerun slots whose latest attempt is unknown: it may have reached its provider and spent.",
    )


class EvaluationRejudgeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    judge: EvaluationJudgeCreateRequest | None = Field(
        default=None,
        description="The judge for these judge attempts only; omit to use the run's judge. The run's judge is kept.",
    )
    only_verdict: EvaluationVerdict | None = Field(
        default=None,
        description="Re-judge only attempts whose latest verdict is this; omit to re-judge every completed attempt.",
    )


class EvaluationBulkActivityResponse(BaseModel):
    """The bulk job the run is processing: ``enqueued`` work items, ``done`` of them finished.

    A rerun-failed item is one candidate attempt and its judge; a re-judge item is one judge attempt.
    """

    model_config = ConfigDict(extra="forbid")

    kind: EvaluationBulkKind
    enqueued: int
    done: int


class EvaluationBulkActionResponse(BaseModel):
    """What one bulk request queued as a single job on the run."""

    model_config = ConfigDict(extra="forbid")

    run_id: str
    kind: EvaluationBulkKind
    count: int
    attempt_ids: list[str] = Field(
        description="New candidate attempts (each with its judge) for rerun_failed; new judge attempts for rejudge."
    )
