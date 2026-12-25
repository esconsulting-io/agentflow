"""Terminal candidate and scoring outcomes passed to durable evaluation persistence."""

from dataclasses import dataclass
from typing import Any, Literal


@dataclass(frozen=True)
class EvaluationCandidateAttemptUpdate:
    """Terminal state captured for one candidate execution."""

    attempt_id: str
    status: Literal["completed", "failed", "unknown"]
    conversation_id: str | None = None
    candidate_answer: str | None = None
    error: str | None = None
    error_category: str | None = None
    failed_turn: int | None = None


@dataclass(frozen=True)
class EvaluationJudgeAttemptUpdate:
    """Terminal state captured for one judge execution."""

    judge_attempt_id: str
    status: Literal["completed", "failed", "unknown"]
    conversation_id: str | None = None
    verdict: dict[str, str] | None = None
    turn_verdicts: list[dict[str, Any]] | None = None
    error: str | None = None
    error_category: str | None = None
