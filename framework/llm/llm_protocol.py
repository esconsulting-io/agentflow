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
    TypedDict,
    runtime_checkable,
)


class ResponseMetadata(TypedDict, total=False):
    """
    Per-turn response metadata shared between Agent and LLM service.

    Input keys are read by create_response(); output keys are populated by
    create_response() as the stream is consumed.
    """

    previous_response_id: str
    response_id: str
    reasoning_summary: str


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
        response_format: dict[str, Any] | None = None,
        max_tokens: int | None = None,
        top_p: float | None = None,
        frequency_penalty: float | None = None,
        presence_penalty: float | None = None,
        stop: list[str] | None = None,
        seed: int | None = None,
        context: Any | None = None,
        reasoning_effort: str | None = None,
        tenant_id: str | None = None,
        model_use_case: str = "chat",
        allow_model_policy_fallback: bool = True,
        require_vision_model: bool = False,
    ) -> Any:
        """Create a chat completion (streaming or non-streaming based on stream parameter)."""
        pass

    @abstractmethod
    async def create_response(
        self,
        messages: list[dict],
        model: str,
        temperature: float,
        stream: bool = True,
        tools: list[dict] | None = None,
        tool_choice: str = "auto",
        response_format: dict[str, Any] | None = None,
        max_tokens: int | None = None,
        top_p: float | None = None,
        frequency_penalty: float | None = None,
        presence_penalty: float | None = None,
        stop: list[str] | None = None,
        seed: int | None = None,
        context: Any | None = None,
        reasoning_effort: str | None = None,
        tenant_id: str | None = None,
        response_metadata: ResponseMetadata | None = None,
        model_use_case: str = "chat",
        allow_model_policy_fallback: bool = True,
        require_vision_model: bool = False,
    ) -> Any:
        """Create a response via litellm.aresponses() for all providers.

        LiteLLM handles provider dispatch internally. The mutable
        *response_metadata* dict may include:
        - input: previous_response_id
        - output: response_id, reasoning_summary
        """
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
        response_format: dict[str, Any] | None = None,
        max_tokens: int | None = None,
        top_p: float | None = None,
        frequency_penalty: float | None = None,
        presence_penalty: float | None = None,
        stop: list[str] | None = None,
        seed: int | None = None,
        reasoning_effort: str | None = None,
        tenant_id: str | None = None,
        model_use_case: str = "batch",
    ) -> list[dict[str, Any]]:
        """
        Create multiple chat completions in parallel with concurrency control.

        Maintains parity with create_chat_completion() - same async pattern, batch version.
        Returns list of result dicts with success, content, usage, cost, error fields.
        """
        pass
