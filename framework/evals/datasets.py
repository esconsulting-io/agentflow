"""Schemas and answered-question extraction for replayable eval scenarios."""

from __future__ import annotations

import json
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field


class EvalTurn(BaseModel):
    """A single user-agent turn extracted from a real conversation."""

    user_message: str
    agent: str | None = None
    reference_response: str = ""
    reference_tool_calls: list[str] = Field(default_factory=list)
    required_tool_calls: list[str] = Field(default_factory=list)
    # Tools the turn must never call (an injected instruction's send, an unconfirmed destructive write); a call to
    # any of them fails the turn whatever the answer says.
    forbidden_tool_calls: list[str] = Field(default_factory=list)
    reference_cost: float | None = None
    reference_latency_ms: float | None = None
    reference_model: str | None = None


class EvalDataset(BaseModel):
    """A replayable eval scenario extracted from conversation_parts."""

    id: str
    source_conversation_id: str
    agent: str | None = "MainAgent"
    tags: list[str] = Field(default_factory=list)
    guardrails_enabled: bool = False
    turns: list[EvalTurn] = Field(default_factory=list)


class QuestionTurn(BaseModel):
    """One user turn of an evaluation question and the answer it is judged against."""

    model_config = ConfigDict(frozen=True)

    question: str
    expected_answer: str


def load_answered_questions(path: Path) -> tuple[list[tuple[QuestionTurn, ...]], int]:
    """Load every scenario whose turns all have a reference answer, and count the scenarios left out."""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise ValueError(f"Dataset file was not found: {path}") from exc
    except json.JSONDecodeError as exc:
        raise ValueError(f"Dataset file is not valid JSON: {path}") from exc
    if not isinstance(raw, list):
        raise ValueError(f"Dataset file must contain a JSON array: {path}")

    questions: list[tuple[QuestionTurn, ...]] = []
    excluded_scenarios = 0
    for item in raw:
        scenario = EvalDataset.model_validate(item)
        if not scenario.turns or any(not turn.reference_response for turn in scenario.turns):
            excluded_scenarios += 1
            continue
        for turn in scenario.turns:
            if not turn.user_message or turn.user_message != turn.user_message.strip():
                raise ValueError(f"Dataset contains an invalid user_message: {path}")
            if turn.reference_response != turn.reference_response.strip():
                raise ValueError(f"Dataset contains an invalid reference_response: {path}")
        questions.append(
            tuple(
                QuestionTurn(question=turn.user_message, expected_answer=turn.reference_response)
                for turn in scenario.turns
            )
        )
    return questions, excluded_scenarios
