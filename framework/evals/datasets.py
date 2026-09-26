"""Schemas and standalone-answer extraction for replayable eval scenarios."""

from __future__ import annotations

import json
from pathlib import Path

from pydantic import BaseModel, Field


class EvalTurn(BaseModel):
    """A single user-agent turn extracted from a real conversation."""

    user_message: str
    agent: str | None = None
    reference_response: str = ""
    reference_tool_calls: list[str] = Field(default_factory=list)
    required_tool_calls: list[str] = Field(default_factory=list)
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


def load_standalone_questions(path: Path) -> tuple[list[tuple[str, str]], int]:
    """Load only independent prompt/answer pairs, skipping unanswered and multi-turn scenarios."""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise ValueError(f"Dataset file was not found: {path}") from exc
    except json.JSONDecodeError as exc:
        raise ValueError(f"Dataset file is not valid JSON: {path}") from exc
    if not isinstance(raw, list):
        raise ValueError(f"Dataset file must contain a JSON array: {path}")

    questions: list[tuple[str, str]] = []
    skipped = 0
    for item in raw:
        scenario = EvalDataset.model_validate(item)
        if len(scenario.turns) != 1:
            skipped += sum(bool(turn.reference_response) for turn in scenario.turns)
            continue
        turn = scenario.turns[0]
        if not turn.reference_response:
            skipped += 1
            continue
        if not turn.user_message or turn.user_message != turn.user_message.strip():
            raise ValueError(f"Dataset contains an invalid user_message: {path}")
        if turn.reference_response != turn.reference_response.strip():
            raise ValueError(f"Dataset contains an invalid reference_response: {path}")
        questions.append((turn.user_message, turn.reference_response))
    return questions, skipped
