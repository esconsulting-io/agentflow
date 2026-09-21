"""Import the existing local eval reference answers as reusable question sets.

Each JSON file under ``eval_datasets/local`` that contains expected answers
becomes one question set. The import keeps every non-empty
``reference_response`` paired with its ``user_message`` and skips turns that do
not have an expected answer. It is an answer-judging import: tool-call
expectations and prior conversation turns are not copied into the standalone
question-set contract.

Usage:
    uv run python -m scripts.eval.import_question_sets \
        --tenant acme \
        --owner-user-id auth0|user
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
from pathlib import Path

from framework.database.connection import close_database, tenant_context
from framework.evals.builtin_environments import register_builtin_eval_environments
from framework.extensions.eval_environments import eval_environment_registry
from framework.identity.principal import local_dev_principal_ref
from framework.services.evaluation_run_service import (
    EvaluationQuestionInput,
    EvaluationQuestionSetInput,
    EvaluationRunService,
)
from scripts.eval.models import EvalDataset

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_DATASET_DIRECTORY = PROJECT_ROOT / "eval_datasets" / "local"


def _eval_environment_for_dataset(path: Path) -> str | None:
    """Resolve a local dataset through the registered eval-environment catalog."""
    register_builtin_eval_environments()
    resolved = eval_environment_registry.resolve_dataset(path.stem)
    return resolved[0] if resolved is not None else None


def load_question_set(path: Path) -> tuple[EvaluationQuestionSetInput | None, int]:
    """Read one legacy dataset without changing its source text."""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise ValueError(f"Dataset file was not found: {path}") from exc
    except json.JSONDecodeError as exc:
        raise ValueError(f"Dataset file is not valid JSON: {path}") from exc
    if not isinstance(raw, list):
        raise ValueError(f"Dataset file must contain a JSON array: {path}")

    questions: list[EvaluationQuestionInput] = []
    skipped_without_expected_answer = 0
    for dataset in raw:
        parsed = EvalDataset.model_validate(dataset)
        for turn in parsed.turns:
            if not turn.reference_response:
                skipped_without_expected_answer += 1
                continue
            if not turn.user_message or turn.user_message != turn.user_message.strip():
                raise ValueError(f"Dataset contains an invalid user_message: {path}")
            if turn.reference_response != turn.reference_response.strip():
                raise ValueError(f"Dataset contains an invalid reference_response: {path}")
            questions.append(
                EvaluationQuestionInput(
                    question=turn.user_message,
                    expected_answer=turn.reference_response,
                )
            )

    if not questions:
        return None, skipped_without_expected_answer
    return EvaluationQuestionSetInput(
        name=path.stem,
        questions=questions,
        eval_environment=_eval_environment_for_dataset(path),
    ), skipped_without_expected_answer


def load_question_sets(paths: list[Path]) -> tuple[list[EvaluationQuestionSetInput], int]:
    """Load the selected legacy files for one bulk database transaction."""
    question_sets: list[EvaluationQuestionSetInput] = []
    skipped_without_expected_answer = 0
    for path in paths:
        question_set, skipped = load_question_set(path)
        if question_set is not None:
            question_sets.append(question_set)
        skipped_without_expected_answer += skipped
    return question_sets, skipped_without_expected_answer


def _resolve_owner_user_id(owner_user_id: str | None, owner_mode: str) -> str:
    if owner_user_id is not None:
        return owner_user_id
    if owner_mode == "dev-bypass":
        return local_dev_principal_ref().user_id
    raise ValueError("--owner-user-id is required unless --owner-mode dev-bypass is used")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tenant", default=os.getenv("TENANT"), required=not bool(os.getenv("TENANT")))
    parser.add_argument("--owner-user-id", default=None)
    parser.add_argument("--owner-mode", choices=("dev-bypass",), default=None)
    parser.add_argument("--dataset-file", action="append", type=Path, dest="dataset_files")
    return parser


async def _main() -> None:
    args = _build_parser().parse_args()
    paths = args.dataset_files or sorted(DEFAULT_DATASET_DIRECTORY.glob("*.json"))
    if not paths:
        raise ValueError("No local eval dataset files were found")
    owner_user_id = _resolve_owner_user_id(args.owner_user_id, args.owner_mode)
    question_sets, skipped = load_question_sets(paths)
    try:
        async with tenant_context(args.tenant):
            question_set_ids = await EvaluationRunService.create_question_sets(
                owner_user_id=owner_user_id,
                question_sets=question_sets,
            )
    finally:
        await close_database()

    for question_set, question_set_id in zip(question_sets, question_set_ids, strict=True):
        print(f"Imported {question_set.name}: {len(question_set.questions)} questions ({question_set_id})")
    if skipped:
        print(f"Skipped {skipped} turn(s) without an expected answer.")


if __name__ == "__main__":
    asyncio.run(_main())
