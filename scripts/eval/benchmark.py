"""Read-only, tenant-local evidence for first-attempt benchmarks. Run against an isolated evaluation DB."""

import argparse
import asyncio
from collections.abc import Iterable
from itertools import groupby
import json
from pathlib import Path
from secrets import SystemRandom
from typing import Any

from jsonschema import Draft202012Validator
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from agentflow_core.artifacts.type_names import INTERNAL_ARTIFACT_TYPES
from agentflow_core.database.connection import close_database, tenant_context, tenant_session_scope
from agentflow_core.database.migration_models import (
    ArtifactInstance,
    ConversationPart,
    EvaluationCandidateAttempt as Candidate,
    EvaluationEnvironmentSession as State,
    EvaluationJudgeAttempt as Judge,
    EvaluationQuestion as Question,
    EvaluationRun,
    NonblockingQuestion,
)
from agentflow_core.evals.judge_contract import EvaluationJudgeContract
from agentflow_core.evals.judge_input import JUDGE_SECTION_HEADINGS
from agentflow_core.evals.judge_reviews import get_run_judge_reviews
from agentflow_core.utils.canonical_json import canonical_json_bytes
from scripts.eval.product import parse_object


def review_case(judge_id: str, message: str) -> dict[str, Any]:
    """Export just the data sections from the persisted judge input, never the response or model settings."""
    if not message:
        raise ValueError("Missing retained judge input")
    lines = message.split("\n")
    sections = lines[lines.index(f"## {JUDGE_SECTION_HEADINGS[0]}") :]
    if sections[::3] != [f"## {name}" for name in JUDGE_SECTION_HEADINGS]:
        raise ValueError("Unsupported judge message framing")
    context, turns, trace = (json.loads(line) for line in sections[1::3])
    if not isinstance(context, dict) or not isinstance(turns, list) or not turns or not isinstance(trace, dict):
        raise ValueError("Missing judge evidence")
    return {"judge_attempt_id": judge_id, "context": context, "turns": turns, "trace": trace}


def _evidence_query(run_id: str):
    return (
        select(
            Question.scenario_id,
            Candidate.id.label("candidate"),
            Judge.id.label("judge"),
            Judge.attempt_number,
            Judge.model_id,
            Judge.reasoning,
            Judge.judge_contract,
            Judge.status,
            Judge.verdict,
            ConversationPart.content,
        )
        .select_from(Question)
        .join(EvaluationRun, EvaluationRun.id == Question.run_id)
        .join(Candidate, Candidate.question_id == Question.id)
        .outerjoin(Judge, Judge.candidate_attempt_id == Candidate.id)
        .outerjoin(
            ConversationPart,
            (ConversationPart.conversation_id == Judge.conversation_id)
            & (ConversationPart.id == "message_" + Judge.id)
            & (ConversationPart.part_type == "user"),
        )
        .where(Question.run_id == run_id, EvaluationRun.status == "completed", Candidate.attempt_number == 1)
    )


async def blind_review(session: AsyncSession, run_id: str) -> dict[str, Any]:
    rows = await session.execute(
        _evidence_query(run_id)
        .with_only_columns(Judge.id, ConversationPart.content)
        .where(
            Judge.attempt_number == 1,
            Judge.status == "completed",
            Judge.verdict["method"].astext == "model",
        )
    )
    cases = [review_case(judge_id, message) for judge_id, message in rows]
    if not cases:
        raise ValueError("No completed first-attempt model judgments")
    SystemRandom().shuffle(cases)
    return {"run_id": run_id, "cases": cases}


class TraceCheck(BaseModel):
    model_config = ConfigDict(extra="forbid")
    scenarios: list[str] = Field(min_length=1)
    trace_schema: dict[str, Any] = Field(alias="schema", min_length=1)


def _validators(checks: dict[str, Any]) -> dict[str, dict[str, Draft202012Validator]]:
    validators: dict[str, dict[str, Draft202012Validator]] = {}
    for name, rule in checks.items():
        check = TraceCheck.model_validate(rule)
        Draft202012Validator.check_schema(check.trace_schema)
        validator = Draft202012Validator(check.trace_schema)
        for scenario in check.scenarios:
            validators.setdefault(scenario, {})[name] = validator

    return validators


async def verify_durable(session: AsyncSession, run_id: str, checks: dict[str, Any]) -> dict[str, Any]:
    """Read published artifacts and clarification records independently of the judge or its trace."""
    validators = _validators(checks)
    rows = (
        await session.execute(
            select(Question.scenario_id, Candidate.id, Candidate.status, Candidate.conversation_id)
            .select_from(Question)
            .join(EvaluationRun, EvaluationRun.id == Question.run_id)
            .join(Candidate, Candidate.question_id == Question.id)
            .where(
                Question.run_id == run_id,
                EvaluationRun.status == "completed",
                Candidate.attempt_number == 1,
                Question.scenario_id.in_(list(validators)),
            )
            .order_by(Question.position, Candidate.candidate_position)
        )
    ).all()
    if not validators or {row.scenario_id for row in rows} != validators.keys():
        raise ValueError("Missing benchmark scenarios")
    states: dict[str, dict[str, list[Any]]] = {
        row.conversation_id: {"artifacts": [], "questions": []}
        for row in rows
        if row.status == "completed" and row.conversation_id is not None
    }
    for conversation, kind, content in await session.execute(
        select(ArtifactInstance.conversation_id, ArtifactInstance.artifact_type, ArtifactInstance.content)
        .where(
            ArtifactInstance.conversation_id.in_(list(states)),
            ArtifactInstance.draft_owner_call_id.is_(None),
            ArtifactInstance.artifact_type.not_in(INTERNAL_ARTIFACT_TYPES),
        )
        .order_by(ArtifactInstance.created_at, ArtifactInstance.id)
    ):
        states[conversation]["artifacts"].append({"type": kind, "content": content})
    for conversation, status, questions, answers in await session.execute(
        select(
            NonblockingQuestion.conversation_id,
            NonblockingQuestion.status,
            NonblockingQuestion.questions,
            NonblockingQuestion.answers,
        )
        .where(NonblockingQuestion.conversation_id.in_(list(states)))
        .order_by(NonblockingQuestion.created_at, NonblockingQuestion.id)
    ):
        states[conversation]["questions"].append({"status": status, "questions": questions, "answers": answers})
    failures, missing = [], []
    for scenario, attempt, status, conversation in rows:
        if status != "completed" or conversation not in states:
            missing.append(attempt)
            continue
        for name, validator in validators[scenario].items():
            if not validator.is_valid(states[conversation]):
                failures.append({"candidate_attempt_id": attempt, "check": name})
    return {"run_id": run_id, "checked": len(rows) - len(missing), "failures": failures, "unverified": missing}


def audit_evidence(rows: Iterable[Any], checks: dict[str, Any]) -> dict[str, Any]:
    """Compare ordered first/replay pairs. Never infer a semantic pass from a trace check."""
    validators = _validators(checks)
    cases = []
    seen = set()
    unverified = []
    for candidate, attempts in groupby(rows, key=lambda row: row.candidate):
        first = next(attempts)
        seen.add(first.scenario_id)
        if first.attempt_number != 1 or not first.content:
            unverified.append(candidate)
            continue
        trace = review_case(first.judge, first.content)["trace"]
        if not isinstance(trace.get("events"), list) or not isinstance(trace.get("artifacts"), list):
            raise ValueError("Incomplete candidate trace")
        contract = EvaluationJudgeContract.model_validate(first.judge_contract).sha256
        judgments = []
        for row in (first, *attempts):
            if row.status != "completed" or row.verdict["method"] != "model":
                continue
            if row is not first and (
                row.content != first.content
                or EvaluationJudgeContract.model_validate(row.judge_contract).sha256 != contract
            ):
                raise ValueError(f"Changed evidence or judge contract for {candidate}")
            judgments.append(
                {
                    "id": row.judge,
                    "attempt": row.attempt_number,
                    "model": row.model_id,
                    "reasoning": row.reasoning,
                    "verdict": row.verdict["verdict"],
                }
            )
        cases.append(
            {
                "scenario_id": first.scenario_id,
                "candidate_attempt_id": candidate,
                "contract": contract,
                "judgments": judgments,
                "checks": {
                    name: validator.is_valid(trace) for name, validator in validators.get(first.scenario_id, {}).items()
                },
            }
        )
    if not seen or validators.keys() - seen:
        raise ValueError("Missing benchmark scenarios")
    failed = [case for case in cases if False in case["checks"].values()]
    paired = [case["judgments"] for case in cases if len(case["judgments"]) == 2]
    return {
        "cases": cases,
        "unverified": unverified,
        "paired": len(paired),
        "unpaired": len(cases) - len(paired),
        "changed": sum(a["verdict"] != b["verdict"] for a, b in paired),
        "failures": [case["candidate_attempt_id"] for case in failed],
        "unsupported_passes": [
            judgment["id"] for case in failed for judgment in case["judgments"] if judgment["verdict"] == "pass"
        ],
    }


async def audit_run(session: AsyncSession, run_id: str, checks: dict[str, Any], replay: int) -> dict[str, Any]:
    if replay <= 1:
        raise ValueError("Choose a replay after the first judgment")
    rows = await session.execute(
        _evidence_query(run_id)
        .where(Judge.attempt_number.in_([1, replay]) | Judge.id.is_(None))
        .order_by(Candidate.id, Judge.attempt_number)
    )
    report = audit_evidence(rows, checks)
    reviews = await get_run_judge_reviews(run_id, session=session)
    labels = {r.judge_attempt_id: r.verdict for r in reviews.labels}
    for case in report["cases"]:
        for judgment in case["judgments"]:
            judgment["human_verdict"] = labels.get(judgment["id"])
    return {"run_id": run_id, "replay": replay, **report}


async def verify_state(session: AsyncSession, run_id: str, expected: dict[str, Any]) -> dict[str, Any]:
    """Compare the entire persisted write set, including any unexpected changes, independently of model scores."""
    if not expected or any(not key or not isinstance(value, dict) for key, value in expected.items()):
        raise ValueError("Provide expected state updates keyed by scenario ID")
    rows = await session.execute(
        select(Question.scenario_id, Candidate.id, Candidate.status, State.state_updates)
        .select_from(Question)
        .join(EvaluationRun, EvaluationRun.id == Question.run_id)
        .join(Candidate, Candidate.question_id == Question.id)
        .outerjoin(
            State,
            (State.conversation_id == Candidate.conversation_id)
            & (State.eval_environment == Question.eval_environment),
        )
        .where(
            Question.run_id == run_id,
            EvaluationRun.status == "completed",
            Candidate.attempt_number == 1,
            Question.scenario_id.in_(expected),
        )
        .order_by(Question.position, Candidate.candidate_position)
    )
    checked = set()
    failures = []
    missing = []
    count = 0
    for scenario, attempt, status, updates in rows:
        checked.add(scenario)
        if status != "completed" or updates is None:
            missing.append({"scenario_id": scenario, "candidate_attempt_id": attempt})
            continue
        count += 1
        if canonical_json_bytes(updates) != canonical_json_bytes(expected[scenario]):
            failures.append({"scenario_id": scenario, "candidate_attempt_id": attempt})
    if checked != expected.keys():
        raise ValueError("Expected scenarios are missing from the completed run")
    return {"run_id": run_id, "checked": count, "failures": failures, "unverified": missing}


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tenant", required=True)
    parser.add_argument("--run-id", required=True)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--blind-review", action="store_true")
    mode.add_argument("--expected-updates", type=Path)
    mode.add_argument("--trace-checks", type=Path)
    mode.add_argument("--durable-checks", type=Path)
    parser.add_argument("--replay", type=int, default=2)
    args = parser.parse_args()
    try:
        async with tenant_context(args.tenant), tenant_session_scope(None) as session:
            if args.blind_review:
                report = await blind_review(session, args.run_id)
            elif args.durable_checks:
                report = await verify_durable(session, args.run_id, parse_object(args.durable_checks.read_bytes()))
            elif args.trace_checks:
                report = await audit_run(
                    session, args.run_id, parse_object(args.trace_checks.read_bytes()), args.replay
                )
            else:
                report = await verify_state(session, args.run_id, parse_object(args.expected_updates.read_bytes()))
    finally:
        await close_database()
    print(json.dumps(report, indent=2))
    if report.get("unverified"):
        raise SystemExit(2)
    if report.get("failures"):
        raise SystemExit(1)


if __name__ == "__main__":
    asyncio.run(main())
