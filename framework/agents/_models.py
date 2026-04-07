"""Shared data models for the agent module."""

import dataclasses
from collections.abc import Awaitable, Callable
from typing import Any

RuntimePromptBlockBuilder = Callable[[], Awaitable[str]]


@dataclasses.dataclass
class ChatTurnResult:
    """Result from a single chat turn (LLM call + streaming)."""

    content: str
    tool_calls: list[dict[str, Any]]
    reasoning: str
    content_start_seq: int
    reasoning_start_seq: int | None


@dataclasses.dataclass
class TurnState:
    """Mutable state for the agent conversation loop in ``_do()``."""

    turn: int = 0
    completed: bool = False
    reflection_attempts: int = 0
    empty_response_retries: int = 0
    force_final_turn: bool = False
