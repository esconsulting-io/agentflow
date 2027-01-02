"""Pure pieces of creating an evaluation run: request validation, its fingerprint, and the row matrix.

``EvaluationRunService.create_run`` owns the transaction, idempotency and job enqueue; these helpers only
validate the request and build the question, candidate and judge rows it persists.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from datetime import datetime
from decimal import Decimal
import json
from typing import TYPE_CHECKING, Any, cast

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from agentflow_core.database.migration_models import (
    EvaluationCandidateAttempt,
    EvaluationJudgeAttempt,
    EvaluationQuestion,
    EvaluationQuestionSet,
    EvaluationRun,
)
from agentflow_core.evals.datasets import EvaluationQuestionInput, QuestionTurn
from agentflow_core.evals.environment_registry import eval_environment_registry
from agentflow_core.evals.question_sets import PackagedEvaluationQuestionSet
from agentflow_core.utils.json_types import JsonObject

if TYPE_CHECKING:
    from agentflow_core.evals.run_models import EvaluationModelConfig
    from agentflow_core.identity.principal import AuthenticatedPrincipal
    from agentflow_core.models.skill_preview import SkillPreviewRun


# The saved-configuration fields an evaluation request's idempotency fingerprint covers.
_FINGERPRINTED_CONFIGURATION_FIELDS = frozenset(
    {
        "agent_id",
        "fingerprint",
        "baseline_run_id",
        "purpose",
        "source_run_id",
        "source_candidate_position",
        "promotion_session_id",
        "promotion_receipt_id",
        "promotion_request_id",
        "promotion_judge_contract_sha256",
        "skill_preview",
    }
)


def fingerprinted_configuration_fields(agent_configuration: JsonObject) -> JsonObject:
    return {key: value for key, value in agent_configuration.items() if key in _FINGERPRINTED_CONFIGURATION_FIELDS}


def turn_rows(turns: Sequence[QuestionTurn]) -> list[dict[str, Any]]:
    """The JSON stored for a question's turns."""
    return [turn.model_dump(exclude_defaults=True) for turn in turns]


def validate_run_request(
    *,
    question_set_ids: Sequence[str],
    agent_id: str,
    candidates: Sequence[EvaluationModelConfig],
    judge_agent_id: str,
    judge: EvaluationModelConfig,
    execution_principal: AuthenticatedPrincipal,
    max_cost_usd: Decimal | None,
    snapshot_questions: Sequence[EvaluationQuestionInput] | None,
    repeat_questions: int,
    skill_preview: SkillPreviewRun | None,
) -> None:
    """Reject a run request that is incomplete, out of range or does not match its skill preview."""
    if (
        (not question_set_ids and skill_preview is None)
        or not agent_id
        or not candidates
        or not judge_agent_id
        or not judge.model_id
    ):
        raise ValueError("Evaluation run must contain at least one question set, one agent, and one model")
    if type(repeat_questions) is not int or not 1 <= repeat_questions <= 5:
        raise ValueError("Evaluation trials per question must be an integer from 1 to 5")
    if repeat_questions > 1 and (max_cost_usd is None or max_cost_usd <= 0):
        raise ValueError("Repeated evaluation trials require a positive shared run cap")
    if len(set(question_set_ids)) != len(question_set_ids):
        raise ValueError("Evaluation run question sets must not contain duplicates")

    if skill_preview is not None and (
        skill_preview.actor_user_id != execution_principal.user_id
        or skill_preview.source.agent_id != agent_id
        or skill_preview.max_cost_usd != max_cost_usd
        or len(candidates) != 2
        or repeat_questions != 1
        or snapshot_questions is None
        or len(snapshot_questions) != len(skill_preview.cases)
    ):
        raise ValueError("Skill preview work does not match its accepted source, cases, actor and cap")
    configuration_keys = [
        json.dumps(
            {
                "model": c.model_id,
                "reasoning": c.reasoning.model_dump(mode="json"),
                "overrides": c.request_overrides,
                **(
                    {"skill_preview": skill_preview.source.content_sha256}
                    if skill_preview is not None and index == 1
                    else {}
                ),
            },
            sort_keys=True,
        )
        for index, c in enumerate(candidates)
    ]
    if len(configuration_keys) != len(set(configuration_keys)):
        raise ValueError("Evaluation candidates must have distinct configurations")


def run_request_fingerprint_fields(
    *,
    name: str | None,
    question_set_ids: Sequence[str],
    agent_id: str,
    candidates: Sequence[EvaluationModelConfig],
    judge_agent_id: str,
    judge: EvaluationModelConfig,
    max_cost_usd: Decimal | None,
    repeat_questions: int,
    snapshot_questions: Sequence[EvaluationQuestionInput] | None,
    source_evaluation: dict[str, Any] | None,
    record_agent_configuration: bool,
    agent_configuration: dict[str, Any] | None,
    source_run_id: str | None = None,
) -> dict[str, Any]:
    """The request fields an idempotent retry must repeat exactly."""
    return {
        **({"source_run_id": source_run_id} if source_run_id is not None else {}),
        **({"name": name} if name is not None else {}),
        "question_set_ids": list(question_set_ids),
        "agent_id": agent_id,
        "candidates": [
            {
                "model_id": candidate.model_id,
                "reasoning": candidate.reasoning.model_dump(mode="json"),
                **(
                    {"request_overrides": candidate.request_overrides}
                    if candidate.request_overrides is not None
                    else {}
                ),
                **({"label": candidate.label} if candidate.label is not None else {}),
            }
            for candidate in candidates
        ],
        "judge_agent_id": judge_agent_id,
        "judge": {
            "model_id": judge.model_id,
            "reasoning": judge.reasoning.model_dump(mode="json"),
            **({"request_overrides": judge.request_overrides} if judge.request_overrides is not None else {}),
        },
        "max_cost_usd": str(max_cost_usd) if max_cost_usd is not None else None,
        **({"repeat_questions": repeat_questions} if repeat_questions != 1 else {}),
        **(
            {"snapshot_questions": [q.model_dump(mode="json") for q in snapshot_questions]}
            if snapshot_questions is not None
            else {}
        ),
        **({"source_evaluation": source_evaluation} if source_evaluation is not None else {}),
        **({"record_agent_configuration": True} if record_agent_configuration else {}),
        **(
            {"agent_configuration": fingerprinted_configuration_fields(agent_configuration)}
            if agent_configuration is not None
            else {}
        ),
    }


def build_question_rows(
    *,
    run_id: str,
    question_set_ids: Sequence[str],
    snapshot_questions: Sequence[EvaluationQuestionInput] | None,
    packaged_question_sets: Mapping[str, PackagedEvaluationQuestionSet],
    question_sets_by_id: Mapping[str, EvaluationQuestionSet],
    repeat_questions: int,
    candidate_count: int,
    new_id: Callable[[str], str],
) -> list[EvaluationQuestion]:
    """The run's ordered questions, each repeated ``repeat_questions`` times in adjacent positions."""
    question_rows = []
    for question_set_id in question_set_ids if snapshot_questions is None else [None]:
        packaged = packaged_question_sets.get(cast(str, question_set_id))
        if snapshot_questions is not None:
            eval_environment = None
            inputs = snapshot_questions
        elif packaged is not None:
            eval_environment = packaged.eval_environment
            inputs = packaged.questions
        else:
            question_set = question_sets_by_id[cast(str, question_set_id)]
            eval_environment = cast(str | None, question_set.eval_environment)
            inputs = [
                EvaluationQuestionInput(
                    turns=item.turns,
                    scenario_id=item.scenario_id,
                    eval_environment=item.eval_environment,
                    tool_mocks=item.tool_mocks,
                    tool_effects_mode=item.tool_effects_mode,
                )
                for item in question_set.questions
            ]
        for item in inputs:
            environment = item.eval_environment if item.eval_environment is not None else eval_environment
            if environment is not None:
                eval_environment_registry.require(environment)
            question_rows.append(
                EvaluationQuestion(
                    id=new_id("question"),
                    run_id=run_id,
                    position=len(question_rows),
                    turns=turn_rows(item.turns),
                    scenario_id=item.scenario_id,
                    eval_environment=environment,
                    tool_mocks=[mock.model_dump(mode="json") for mock in item.tool_mocks],
                    tool_effects_mode="isolated" if item.tool_effects_mode is None else item.tool_effects_mode,
                )
            )
    if not question_rows:
        raise ValueError("Selected question sets contain no questions")
    if repeat_questions > 1:
        if len(question_rows) * repeat_questions * candidate_count > 1000:
            raise ValueError("Repeated evaluations support at most 1000 question/model samples")
        question_rows = [
            EvaluationQuestion(
                id=new_id("question"),
                run_id=run_id,
                position=position * repeat_questions + trial,
                turns=question.turns,
                scenario_id=question.scenario_id,
                eval_environment=question.eval_environment,
                tool_mocks=question.tool_mocks,
                tool_effects_mode=question.tool_effects_mode,
            )
            for position, question in enumerate(question_rows)
            for trial in range(repeat_questions)
        ]
    return question_rows


def question_texts(turns: list[dict[str, Any]]) -> tuple[str, ...]:
    """A question's identity across runs: its turns' questions, whitespace collapsed and case folded."""
    return tuple(" ".join(turn["question"].split()).casefold() for turn in turns)


async def reject_reused_validation_questions(
    session: AsyncSession,
    question_rows: Sequence[EvaluationQuestion],
    *,
    agent_configuration: dict[str, Any] | None,
    source_evaluation: dict[str, Any] | None,
) -> None:
    """Refuse a validation run that repeats a question its compared runs already asked."""
    splits = {q.turns[0].get("review_split") for q in question_rows}
    if "holdout" in splits and len(splits) > 1:
        raise ValueError("Run validation questions separately from development questions.")
    if any(q.turns[0].get("reviewed_turn_count") for q in question_rows):
        if len(splits) != 1 or not all(q.turns[0].get("reviewed_turn_count") for q in question_rows):
            raise ValueError("Use one judge dataset split per run, separate from agent questions.")
        split = next(iter(splits))
        if split is not None:
            ids = {q.scenario_id for q in question_rows}
            if None in ids:
                raise ValueError("Each reviewed example must identify its source answer.")
            conflict = await session.scalar(
                select(EvaluationQuestion.id)
                .where(
                    EvaluationQuestion.scenario_id.in_(ids),
                    EvaluationQuestion.turns[0]["reviewed_turn_count"].astext.is_not(None),
                    EvaluationQuestion.turns[0]["review_split"].astext.is_distinct_from(split),
                )
                .limit(1)
            )
            if conflict is not None:
                raise ValueError("This reviewed answer was already used in a different split.")
    validation_sources: set[str] = set()
    replaying_holdout = (
        "holdout" in splits and agent_configuration is not None and agent_configuration.get("purpose") == "comparison"
    )
    if agent_configuration is not None and (agent_configuration.get("purpose") == "validation" or replaying_holdout):
        validation_sources.update(
            agent_configuration[key]
            for key in ("source_run_id", "baseline_run_id")
            if agent_configuration.get(key) is not None
        )
    if source_evaluation is not None and source_evaluation.get("validation_question_set_ids"):
        validation_sources.add(source_evaluation["run_id"])
    if validation_sources:
        previous_turns = (
            await session.scalars(
                select(EvaluationQuestion.turns).where(EvaluationQuestion.run_id.in_(validation_sources))
            )
        ).all()
        prior_questions = {
            question_texts(turns)
            for turns in previous_turns
            if not replaying_holdout or turns[0].get("review_split") != "holdout"
        }
        if any(question_texts(cast(Any, question.turns)) in prior_questions for question in question_rows):
            raise ValueError(
                "These questions were already used in this comparison; choose different validation questions"
            )


def build_candidate_attempts(
    question_rows: Sequence[EvaluationQuestion],
    *,
    agent_id: str,
    candidates: Sequence[EvaluationModelConfig],
    now: datetime,
    new_id: Callable[[str], str],
) -> list[EvaluationCandidateAttempt]:
    """One pending first attempt per question and candidate, in question-then-candidate order."""
    return [
        EvaluationCandidateAttempt(
            id=new_id("attempt"),
            question_id=question.id,
            agent_id=agent_id,
            model_id=candidate.model_id,
            reasoning=candidate.reasoning.model_dump(mode="json"),
            request_overrides=candidate.request_overrides,
            label=candidate.label,
            candidate_position=candidate_position,
            attempt_number=1,
            status="pending",
            created_at=now,
            updated_at=now,
        )
        for question in question_rows
        for candidate_position, candidate in enumerate(candidates)
    ]


def build_judge_attempts(
    candidate_rows: Sequence[EvaluationCandidateAttempt],
    *,
    judge_agent_id: str,
    judge: EvaluationModelConfig,
    now: datetime,
    new_id: Callable[[str], str],
) -> list[EvaluationJudgeAttempt]:
    """One pending first judge attempt per candidate attempt."""
    return [
        EvaluationJudgeAttempt(
            id=new_id("judge"),
            candidate_attempt_id=attempt.id,
            judge_agent_id=judge_agent_id,
            model_id=judge.model_id,
            reasoning=judge.reasoning.model_dump(mode="json"),
            attempt_number=1,
            status="pending",
            created_at=now,
            updated_at=now,
        )
        for attempt in candidate_rows
    ]


async def lock_question_sets(
    session: AsyncSession, database_question_set_ids: Sequence[str]
) -> dict[str, EvaluationQuestionSet]:
    """Load and row-lock the stored question sets the run snapshots, with their questions."""
    question_sets = (
        list(
            await session.scalars(
                select(EvaluationQuestionSet)
                .where(EvaluationQuestionSet.id.in_(database_question_set_ids))
                .options(selectinload(EvaluationQuestionSet.questions))
                .with_for_update()
            )
        )
        if database_question_set_ids
        else []
    )
    return {cast(str, question_set.id): question_set for question_set in question_sets}


def missing_question_set_id(
    question_set_ids: Sequence[str],
    *,
    snapshot_questions: Sequence[EvaluationQuestionInput] | None,
    question_sets_by_id: Mapping[str, EvaluationQuestionSet],
    packaged_question_sets: Mapping[str, PackagedEvaluationQuestionSet],
) -> str | None:
    """The first requested question set that is neither stored nor packaged, when questions are not snapshotted."""
    return next(
        (
            question_set_id
            for question_set_id in question_set_ids
            if snapshot_questions is None
            and question_set_id not in question_sets_by_id
            and question_set_id not in packaged_question_sets
        ),
        None,
    )


def build_run_row(
    *,
    run_id: str,
    job_id: str,
    name: str | None,
    execution_principal: AuthenticatedPrincipal,
    question_set_ids: Sequence[str],
    source_evaluation: dict[str, Any] | None,
    agent_configuration: dict[str, Any] | None,
    max_cost_usd: Decimal | None,
    judge: EvaluationModelConfig,
    repeat_questions: int,
    now: datetime,
) -> EvaluationRun:
    """The queued run row that owns the question matrix and its active job."""
    return EvaluationRun(
        id=run_id,
        name=name,
        owner_user_id=execution_principal.user_id,
        status="queued",
        active_job_id=job_id,
        question_set_ids=list(question_set_ids),
        trials_per_question=repeat_questions,
        source_evaluation=source_evaluation,
        agent_configuration=agent_configuration,
        max_cost_usd=max_cost_usd,
        judge_model_id=judge.model_id,
        judge_reasoning=judge.reasoning.model_dump(mode="json"),
        judge_request_overrides=judge.request_overrides,
        created_at=now,
        updated_at=now,
    )
