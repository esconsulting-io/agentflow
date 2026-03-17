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
