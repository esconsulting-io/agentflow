"""Shared data models for the agent module."""

import dataclasses
from typing import Any


@dataclasses.dataclass
class ChatTurnResult:
    """Result from a single chat turn (LLM call + streaming)."""

    content: str
    tool_calls: list[dict[str, Any]]
    reasoning: str
    content_start_seq: int
    reasoning_start_seq: int | None
    durable_text_part_id: str | None = None
    # Provider-native reasoning blocks (Anthropic extended thinking). Each
    # block carries a signature required for round-trip on continuation
    # turns with tool_use; passing the plain ``reasoning`` text alone loses
    # the signature and silently downgrades extended thinking on turn 2+.
    thinking_blocks: list[dict[str, Any]] | None = None


@dataclasses.dataclass
class TurnState:
    """Mutable state for the agent conversation loop in ``_do()``."""

    turn: int = 0
    completed: bool = False
    reflection_attempts: int = 0
    empty_response_retries: int = 0
    force_final_turn: bool = False
