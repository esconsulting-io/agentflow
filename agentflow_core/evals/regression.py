"""Compare persisted product verdicts without running another judge or averaging away regressions."""

from typing import Any, Literal, cast

from pydantic import BaseModel, ConfigDict, Field, StrictInt

from agentflow_core.evals.judge_contract import JUDGE_SERIALIZATION_VERSION, EvaluationJudgeContract
from agentflow_core.llm.reasoning import ReasoningConfig
from agentflow_core.utils.canonical_json import sorted_json_sha256


class _Projection(BaseModel):
    # Project the public run DTO; unrelated response additions are not part of the gate.
    model_config = ConfigDict(extra="ignore")


class _Verdict(_Projection):
    verdict: Literal["pass", "fail"]
    reason: str
    method: Literal["model", "tool_requirements", "verdict_match"] = "model"


class _TurnVerdict(_Verdict):
    turn: StrictInt = Field(ge=1)


class _Judge(_Projection):
    id: str
    model_id: str
    reasoning: dict[str, Any]
    attempt_number: StrictInt = Field(ge=1)
    status: str
    verdict: _Verdict | None
    turn_verdicts: list[_TurnVerdict] | None
    judge_contract: EvaluationJudgeContract | None = None


class _Candidate(_Projection):
    id: str
    candidate_position: StrictInt = Field(ge=0)
    model_id: str | None
    reasoning: dict[str, Any]
    request_overrides: dict[str, Any] | None = Field(default=None, exclude=True)
    request_overrides_sha256: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    attempt_number: StrictInt = Field(ge=1)
    status: str
    judge_attempts: list[_Judge]


class _Question(_Projection):
    position: StrictInt = Field(ge=0)
    scenario_id: str | None
    turns: list[dict[str, Any]] = Field(min_length=1)
    eval_environment: str | None
    tool_mocks: list[dict[str, Any]]
    tool_effects_mode: Literal["live", "isolated"] | None = None
    candidate_attempts: list[_Candidate]


class _Configuration(_Projection):
    fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")


class ProductRunReceipt(_Projection):
    id: str
    status: str
    agent_configuration: _Configuration | None
    questions: list[_Question] = Field(min_length=1)


class IncomparableRuns(ValueError):
    """The supplied receipts cannot establish a paired regression decision."""


def request_overrides_digest(value: dict[str, Any] | None) -> str:
    """Bind the exact stored per-call settings without exporting private prompt/resource payloads."""
    return sorted_json_sha256(value)


def _candidate_request_digest(candidate: _Candidate) -> str:
    retained = candidate.request_overrides_sha256
    if "request_overrides" in candidate.model_fields_set:
        actual = request_overrides_digest(candidate.request_overrides)
        if retained is not None and retained != actual:
            raise IncomparableRuns("Candidate request settings do not match their retained digest")
        return actual
    if retained is None:
        raise IncomparableRuns("Candidate request settings were not exported; snapshot the saved run again")
    return retained


def _latest(items: list[Any], *, kind: str) -> Any:
    if not items or len({item.attempt_number for item in items}) != len(items):
        raise IncomparableRuns(f"{kind} attempts are missing or ambiguous")
    return max(items, key=lambda item: item.attempt_number)


def _scored(question: _Question, position: int) -> tuple[_Candidate, _Judge, EvaluationJudgeContract, _Verdict]:
    attempt = _latest(
        [item for item in question.candidate_attempts if item.candidate_position == position], kind="Candidate"
    )
    judge = _latest(attempt.judge_attempts, kind="Judge")
    if attempt.status != "completed" or judge.status != "completed":
        raise IncomparableRuns("Every selected candidate and latest judge must have completed")
    if judge.verdict is None or judge.verdict.verdict not in {"pass", "fail"}:
        raise IncomparableRuns("A latest judge verdict is unavailable")
    if judge.judge_contract is None:
        raise IncomparableRuns("An unversioned historical judge attempt is incomparable")
    if not attempt.model_id:
        raise IncomparableRuns("The candidate model identity was not retained")
    deterministic = judge.verdict.method == "tool_requirements"
    # v3 introduced deterministic tool checks. Retain its receipts under their original digest.
    if deterministic and judge.judge_contract.serialization_version not in {
        "agentflow-judge-json-sections/v3",
        "agentflow-judge-json-sections/v7",
        JUDGE_SERIALIZATION_VERSION,
    }:
        raise IncomparableRuns("Tool-requirement scores require the versioned deterministic scoring contract")
    if judge.turn_verdicts is None:
        raise IncomparableRuns("The judge's per-turn evidence is incomplete or inconsistent")
    turn_numbers = [turn.turn for turn in judge.turn_verdicts]
    if deterministic:
        valid_turns = (
            bool(turn_numbers)
            and turn_numbers == sorted(set(turn_numbers))
            and all(1 <= turn <= len(question.turns) for turn in turn_numbers)
            and judge.verdict.verdict == "fail"
            and all(turn.verdict == "fail" for turn in judge.turn_verdicts)
        )
    else:
        valid_turns = turn_numbers == list(range(1, len(question.turns) + 1))
    if not valid_turns or (judge.verdict.verdict == "pass") != all(
        turn.verdict == "pass" for turn in judge.turn_verdicts
    ):
        raise IncomparableRuns("The judge's per-turn evidence is incomplete or inconsistent")
    return attempt, judge, judge.judge_contract, judge.verdict


def _question_identity(question: _Question) -> str:
    if any(
        not isinstance(turn.get("expected_answer"), str) or not turn["expected_answer"].strip()
        for turn in question.turns
    ):
        raise IncomparableRuns("Every turn must retain a nonempty reference answer")
    return sorted_json_sha256(
        {
            "scenario_id": question.scenario_id,
            "turns": question.turns,
            "eval_environment": question.eval_environment,
            "tool_mocks": question.tool_mocks,
            **({"tool_effects_mode": question.tool_effects_mode} if question.tool_effects_mode is not None else {}),
        }
    )


def compare_product_runs(
    baseline: ProductRunReceipt,
    candidate: ProductRunReceipt,
    *,
    baseline_position: int = 0,
    candidate_position: int = 0,
) -> dict[str, Any]:
    """A receipt-level check; it does not attest the source deployed behind either run."""
    if baseline.id == candidate.id:
        raise IncomparableRuns("Baseline and candidate must be different persisted runs")
    if baseline.status != "completed" or candidate.status != "completed":
        raise IncomparableRuns("Both runs must be completed")
    if baseline.agent_configuration is None or candidate.agent_configuration is None:
        raise IncomparableRuns("Both runs must retain their agent configuration")
    if baseline.agent_configuration.fingerprint != candidate.agent_configuration.fingerprint:
        raise IncomparableRuns("Agent configurations differ; this is not a same-configuration regression replay")
    before = {question.position: question for question in baseline.questions}
    after = {question.position: question for question in candidate.questions}
    if (
        len(before) != len(baseline.questions)
        or len(after) != len(candidate.questions)
        or before.keys() != after.keys()
    ):
        raise IncomparableRuns("Question positions differ or are duplicated")
    decisions = []
    scoring_contracts = set()
    for position, question in sorted(before.items()):
        other = after[position]
        reference_digest = _question_identity(question)
        if reference_digest != _question_identity(other):
            raise IncomparableRuns(f"Question/reference/fixture inputs changed at position {position}")
        original, original_judge, original_contract, original_verdict = _scored(question, baseline_position)
        revised, revised_judge, revised_contract, revised_verdict = _scored(other, candidate_position)
        if original.model_id != revised.model_id or original.reasoning != revised.reasoning:
            raise IncomparableRuns("Candidate model or reasoning changed")
        request_digest = _candidate_request_digest(original)
        if request_digest != _candidate_request_digest(revised):
            raise IncomparableRuns("Candidate request settings changed")
        left = (original_judge.model_id, sorted_json_sha256(original_judge.reasoning), original_contract.sha256)
        right = (revised_judge.model_id, sorted_json_sha256(revised_judge.reasoning), revised_contract.sha256)
        if left != right:
            raise IncomparableRuns("Judge model, reasoning, rubric or serialization changed")
        scoring_contracts.add(left)
        old, new = original_verdict.verdict, revised_verdict.verdict
        decisions.append(
            {
                "position": position,
                "scenario_id": question.scenario_id,
                "reference_sha256": reference_digest,
                "request_overrides_sha256": request_digest,
                "baseline_attempt_id": original.id,
                "candidate_attempt_id": revised.id,
                "baseline_judge_id": original_judge.id,
                "candidate_judge_id": revised_judge.id,
                "baseline": old,
                "candidate": new,
                "regression": old == "pass" and new == "fail",
                "improvement": old == "fail" and new == "pass",
            }
        )
    if len(scoring_contracts) != 1:
        raise IncomparableRuns("A run contains mixed scoring contracts")
    regressions = sum(item["regression"] for item in decisions)
    return {
        "schema_version": 1,
        "baseline_run_id": baseline.id,
        "candidate_run_id": candidate.id,
        "agent_configuration_sha256": baseline.agent_configuration.fingerprint,
        "judge_contract_sha256": next(iter(scoring_contracts))[2],
        "status": "regression" if regressions else "pass",
        "regressions": regressions,
        "improvements": sum(item["improvement"] for item in decisions),
        "decisions": decisions,
    }


class ProductQuestionScore(BaseModel):
    """Content-free identity and verdict for one exact persisted scoring attempt."""

    model_config = ConfigDict(extra="forbid")

    position: int = Field(ge=0)
    reference_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    candidate_attempt_id: str
    judge_attempt_id: str
    model_id: str
    reasoning: ReasoningConfig
    judge_model_id: str
    judge_reasoning: ReasoningConfig
    judge_contract_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    verdict: Literal["pass", "fail"]


class ProductScoringReceipt(BaseModel):
    model_config = ConfigDict(extra="forbid")

    run_id: str
    candidate_position: int = Field(ge=0)
    configuration_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    questions: list[ProductQuestionScore] = Field(min_length=1)


def product_scoring_receipt(
    run: ProductRunReceipt, *, candidate_position: int, require_request_settings: bool = False
) -> ProductScoringReceipt:
    """Freeze scored attempt IDs now; a later rerun or rejudge cannot silently replace them."""
    if run.status != "completed" or run.agent_configuration is None:
        raise IncomparableRuns("A completed run with its recorded configuration is required")
    if len({question.position for question in run.questions}) != len(run.questions):
        raise IncomparableRuns("Question positions are duplicated")
    scores = []
    for question in sorted(run.questions, key=lambda item: item.position):
        candidate, judge, contract, verdict = _scored(question, candidate_position)
        if require_request_settings:
            _candidate_request_digest(candidate)
        scores.append(
            ProductQuestionScore(
                position=question.position,
                reference_sha256=_question_identity(question),
                candidate_attempt_id=candidate.id,
                judge_attempt_id=judge.id,
                model_id=cast(str, candidate.model_id),
                reasoning=ReasoningConfig.model_validate(candidate.reasoning),
                judge_model_id=judge.model_id,
                judge_reasoning=ReasoningConfig.model_validate(judge.reasoning),
                judge_contract_sha256=contract.sha256,
                verdict=verdict.verdict,
            )
        )
    return ProductScoringReceipt(
        run_id=run.id,
        candidate_position=candidate_position,
        configuration_fingerprint=run.agent_configuration.fingerprint,
        questions=scores,
    )


def product_question_references(run: ProductRunReceipt) -> list[tuple[int, str]]:
    """Frozen question identities do not depend on a run's later rejudge/retry status."""
    if len({question.position for question in run.questions}) != len(run.questions):
        raise IncomparableRuns("Question positions are duplicated")
    return [
        (question.position, _question_identity(question))
        for question in sorted(run.questions, key=lambda q: q.position)
    ]
