"""Read-only question sets shipped with registered eval environments."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from framework.evals.builtin_environments import register_builtin_eval_environments
from framework.evals.datasets import EvaluationQuestionInput
from framework.extensions.eval_environments import eval_environment_registry
from framework.extensions.registry import extension_registry


@dataclass(frozen=True)
class PackagedEvaluationQuestionSet:
    id: str
    name: str
    eval_environment: str | None
    questions: tuple[EvaluationQuestionInput, ...]
    excluded_scenario_count: int


@dataclass(frozen=True)
class _QuestionSetSource:
    id: str
    name: str
    eval_environment: str | None
    scenario_file: Path


def packaged_question_set_id(eval_environment: str, dataset_id: str) -> str:
    return f"packaged:agentflow:{eval_environment}:{dataset_id}"


def _question_set_sources() -> tuple[_QuestionSetSource, ...]:
    register_builtin_eval_environments()
    builtin_sources = [
        _QuestionSetSource(
            id=packaged_question_set_id(environment_name, dataset.id),
            name=dataset.question_set_name,
            eval_environment=environment_name,
            scenario_file=dataset.scenario_file,
        )
        for environment_name, dataset in eval_environment_registry.question_set_datasets()
        if dataset.question_set_name is not None and dataset.scenario_file is not None
    ]
    extension_sources = [
        _QuestionSetSource(
            id=f"packaged:extension:{loaded.descriptor.id}:{question_set.id}",
            name=question_set.name,
            eval_environment=question_set.eval_environment,
            scenario_file=question_set.scenario_file,
        )
        for loaded in extension_registry.list()
        for question_set in loaded.descriptor.evaluation_question_sets
    ]
    return (*builtin_sources, *extension_sources)


def load_packaged_question_set(
    source: _QuestionSetSource,
) -> PackagedEvaluationQuestionSet:
    from framework.evals.datasets import load_answered_questions

    if source.eval_environment is not None:
        eval_environment_registry.require(source.eval_environment)
    questions, excluded_scenario_count = load_answered_questions(source.scenario_file)
    for question in questions:
        if question.eval_environment is not None:
            eval_environment_registry.require(question.eval_environment)
    if not questions:
        raise ValueError(f"Packaged evaluation question set {source.id!r} contains no answered questions")
    return PackagedEvaluationQuestionSet(
        id=source.id,
        name=source.name,
        eval_environment=source.eval_environment,
        questions=tuple(questions),
        excluded_scenario_count=excluded_scenario_count,
    )


def find_packaged_question_set(question_set_id: str) -> PackagedEvaluationQuestionSet | None:
    source = next((item for item in _question_set_sources() if item.id == question_set_id), None)
    return load_packaged_question_set(source) if source is not None else None


def packaged_question_set_count() -> int:
    return len(_question_set_sources())


def packaged_question_set_page(*, offset: int, limit: int) -> list[PackagedEvaluationQuestionSet]:
    return [load_packaged_question_set(source) for source in _question_set_sources()[offset : offset + limit]]


__all__ = [
    "PackagedEvaluationQuestionSet",
    "find_packaged_question_set",
    "load_packaged_question_set",
    "packaged_question_set_count",
    "packaged_question_set_id",
    "packaged_question_set_page",
]
