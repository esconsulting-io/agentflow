"""Read-only agreement reports for human labels on exact persisted product judge attempts."""

from datetime import datetime
import json
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from agentflow_core.evals.regression import IncomparableRuns, ProductRunReceipt


class _LabelIdentity(BaseModel):
    model_config = ConfigDict(extra="forbid")

    run_id: str = Field(min_length=1)
    judge_attempt_id: str = Field(min_length=1)
    annotator_id: str = Field(min_length=1)


class HumanJudgeLabel(_LabelIdentity):
    verdict: Literal["pass", "fail"]


class Abstention(_LabelIdentity):
    verdict: Literal["insufficient_evidence"]


class JudgeReview(HumanJudgeLabel):
    revision: int = Field(strict=True, ge=1)
    reviewed_at: datetime


class HumanJudgeLabels(BaseModel):
    model_config = ConfigDict(extra="forbid")

    labels: list[JudgeReview | HumanJudgeLabel | Abstention]


class JudgeConfusionMatrix(BaseModel):
    both_pass: int
    both_fail: int
    judge_pass_human_fail: int
    judge_fail_human_pass: int

    def agreement_metrics(self) -> dict[str, int | float | None]:
        human_pass = self.both_pass + self.judge_fail_human_pass
        judge_pass = self.both_pass + self.judge_pass_human_fail
        count = human_pass + self.both_fail + self.judge_pass_human_fail
        agreed = self.both_pass + self.both_fail
        # Integer products avoid rounding the chance agreement to one before division.
        expected = human_pass * judge_pass + (count - human_pass) * (count - judge_pass)
        denominator = count * count - expected
        return {
            "count": count,
            "agreement": agreed / count if count else None,
            "tpr": self.both_pass / human_pass if human_pass else None,
            "tnr": self.both_fail / (count - human_pass) if count != human_pass else None,
            "cohen_kappa": (agreed * count - expected) / denominator if denominator else None,
        }


def calibrate_product_judges(runs: list[ProductRunReceipt], labels: HumanJudgeLabels) -> dict[str, Any]:
    """Do not mix rubric/model versions or substitute a latest rejudge for the labelled attempt."""
    judges = {}
    if len({run.id for run in runs}) != len(runs):
        raise IncomparableRuns("Duplicate product run receipts")
    for run in runs:
        for question in run.questions:
            for candidate in question.candidate_attempts:
                for judge in candidate.judge_attempts:
                    identity = run.id, judge.id
                    if identity in judges:
                        raise IncomparableRuns("Duplicate judge attempt identity in product receipts")
                    judges[identity] = judge
    groups = {}
    seen = set()
    abstentions = []
    for label in labels.labels:
        identity = label.run_id, label.judge_attempt_id
        if identity in seen:
            raise IncomparableRuns("A judge attempt has multiple human labels; adjudicate before calibration")
        seen.add(identity)
        judge = judges.get(identity)
        if judge is None:
            raise IncomparableRuns("A human label references an absent product judge attempt")
        if judge.status != "completed" or judge.verdict is None or judge.judge_contract is None:
            raise IncomparableRuns("Labelled judges must have completed, versioned product verdicts")
        if isinstance(label, Abstention):
            abstentions.append(label.model_dump())
            continue
        key = (
            judge.model_id,
            json.dumps(judge.reasoning, sort_keys=True),
            judge.judge_contract.sha256,
            judge.verdict.method,
        )
        group = groups.setdefault(
            key,
            {
                "model_id": judge.model_id,
                "method": judge.verdict.method,
                "reasoning": judge.reasoning,
                "judge_contract_sha256": judge.judge_contract.sha256,
                "serialization_version": judge.judge_contract.serialization_version,
                "confusion_matrix": {
                    "both_pass": 0,
                    "both_fail": 0,
                    "judge_pass_human_fail": 0,
                    "judge_fail_human_pass": 0,
                },
                "labels": [],
            },
        )
        human_pass, judge_pass = label.verdict == "pass", judge.verdict.verdict == "pass"
        outcome = (
            ("both_pass" if judge_pass else "both_fail")
            if human_pass == judge_pass
            else ("judge_pass_human_fail" if judge_pass else "judge_fail_human_pass")
        )
        group["confusion_matrix"][outcome] += 1
        group["labels"].append(
            {**label.model_dump(mode="json", exclude_none=True), "judge_verdict": judge.verdict.verdict}
        )
    for group in groups.values():
        group.update(JudgeConfusionMatrix(**group["confusion_matrix"]).agreement_metrics())
    return {
        "status": "diagnostic",
        "label_count": len(seen) - len(abstentions),
        "abstentions": abstentions,
        "groups": list(groups.values()),
    }
