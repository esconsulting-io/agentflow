"""
This module provides the core LLM service interface protocol.

The LLMService protocol defines a consistent interface for LLM implementations.
The primary implementation is LiteLLMService which supports 100+ providers.
"""

from __future__ import annotations

from abc import abstractmethod
from typing import (
    Any,
    Protocol,
    runtime_checkable,
)



@runtime_checkable
class LLMService(Protocol):
    """Protocol defining the interface for interacting with an LLM."""

    @abstractmethod
    async def create_chat_completion(
        self,
        messages: list[dict],
        model: str,
        temperature: float,
        stream: bool = True,
        tools: list[dict] | None = None,
        tool_choice: str = "auto",
        response_format: dict[str, str] | None = None,
        max_tokens: int | None = None,
        top_p: float | None = None,
        frequency_penalty: float | None = None,
        presence_penalty: float | None = None,
        stop: list[str] | None = None,
        seed: int | None = None,
        context: Any | None = None,
        # OpenAI reasoning parameters for o1 models
        reasoning_effort: str | None = None,
        include_reasoning: bool | None = None,
    ) -> Any:
        """Create a chat completion (streaming or non-streaming based on stream parameter)."""
        pass



