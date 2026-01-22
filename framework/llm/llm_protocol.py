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
        reasoning_effort: str | None = None,
        tenant_id: str | None = None,
    ) -> Any:
        """Create a chat completion (streaming or non-streaming based on stream parameter)."""
        pass

    @abstractmethod
    async def create_batch_completion(
        self,
        message_sets: list[list[dict]],
        model: str,
        temperature: float,
        max_concurrent: int = 10,
        stream: bool = False,
        tools: list[dict] | None = None,
        tool_choice: str = "auto",
        response_format: dict[str, str] | None = None,
        max_tokens: int | None = None,
        top_p: float | None = None,
        frequency_penalty: float | None = None,
        presence_penalty: float | None = None,
        stop: list[str] | None = None,
        seed: int | None = None,
        reasoning_effort: str | None = None,
        tenant_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """
        Create multiple chat completions in parallel with concurrency control.
        
        Maintains parity with create_chat_completion() - same async pattern, batch version.
        Returns list of result dicts with success, content, usage, cost, error fields.
        """
        pass



