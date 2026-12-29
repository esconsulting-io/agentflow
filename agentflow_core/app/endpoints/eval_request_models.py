"""Evaluation judge, budget and rerun request contracts."""

from __future__ import annotations

from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictStr

from agentflow_core.evals.run_models import EvaluationBulkKind, EvaluationVerdict
from agentflow_core.evals.run_requests import EvaluationJudgeCreateRequest
from agentflow_core.llm.reasoning import ReasoningConfig


class EvaluationRequestLookup(BaseModel):
    model_config = ConfigDict(extra="forbid")

    run_id: str | None
    cancel_requested: bool
    owner_user_id: str
    tenant_name: str
    authority_sha256: str


class ReviewSetRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    split: Literal["development", "holdout"]
    ai_labels: dict[str, Literal["pass", "fail"]] | None = None


class EvaluationJudgeResponse(BaseModel):
    """The judge model and reasoning every judge attempt of a run dispatches with, reruns included."""

    model_config = ConfigDict(extra="forbid")

    model_id: str
    reasoning: ReasoningConfig


class EvaluationBudgetLimitResponse(BaseModel):
    """A cap and its admission counter.

    ``settled_usd`` is exact charges only. ``held_usd`` is retained holds on calls
    that were admitted and have no exact charge yet, so money may have moved; it
    is never a cost. ``remaining_usd`` is the cap less both.
    Run caps reserve each call's price ceiling until settlement.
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


class EvaluationMonthlyBudgetResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    budget_status: Literal["available", "unavailable"]
    budget_unavailable_reason: str | None
    shared_budget: EvaluationBudgetLimitResponse | None
    user_budget: EvaluationBudgetLimitResponse | None


class EvaluationRunPreflightResponse(EvaluationMonthlyBudgetResponse):
    """What a run would dispatch and the enforced limits each provider call is admitted against.

    Slots are agent turns; each can make several provider calls. Without
    ``max_cost_usd`` the run draws on these monthly limits until they deny;
    with it, each candidate and judge call must also fit the remaining run budget.
    """

    model_config = ConfigDict(extra="forbid")

    candidate_slots: int
    judge_slots: int
    judge: EvaluationJudgeResponse
    max_cost_usd: Decimal | None
    added_tools_with_effects: list[str] = Field(
        default_factory=list,
        description="Tools a candidate adds, required ones included, that declare effects. A live question runs them; "
        "an isolated question only answers them from its saved tool responses.",
    )
    added_tools_with_undeclared_effects: list[str] = Field(
        default_factory=list,
        description="Tools a candidate adds whose effects nobody declared. They run, and are isolated, like tools "
        "with effects.",
    )
    tool_effects_to_acknowledge: list[str] = Field(
        description="The tools a launch's acknowledged_tool_effects must name: both lists above when any question "
        "runs tools live, else none.",
    )


class EvaluationRerunRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    acknowledged_tool_effects: list[StrictStr] = Field(
        default_factory=list,
        max_length=200,
        description="Exactly the tools with effects the rerun candidates' setups add, when a rerun question runs "
        "tools live; a refused rerun names them. Otherwise none.",
    )


class EvaluationRerunFailedRequest(EvaluationRerunRequest):
    errors_only: StrictBool = Field(default=False, description="Skip answers with a completed fail verdict.")
    include_unknown: StrictBool = Field(
        default=True,
        description="Also rerun slots whose latest attempt is unknown: it may have reached its provider and spent.",
    )


class EvaluationRejudgeRequest(BaseModel):
    errors_only: StrictBool = Field(default=False, description="Retry only failed judge executions on saved answers.")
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
