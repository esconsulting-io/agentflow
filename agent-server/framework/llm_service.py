"""
agent-server/framework/llm_service.py

This module provides the core LLM (Language Model) service interface and implementation.
It handles:

1. LLM Protocol: Defines the interface for interacting with language models
2. OpenAI Integration: Implements the protocol using OpenAI's API
3. Retry Logic: Handles connection and timeout errors with exponential backoff
4. Streaming Support: Manages both streaming and non-streaming completions
5. Parameter Validation: Ensures proper formatting of LLM requests

The module uses a Protocol-based design to allow for different LLM implementations
while maintaining a consistent interface. The OpenAICompletionService provides
the default implementation with robust error handling and retry mechanisms.

Key features:
- Protocol-based design for flexibility
- Automatic retry with exponential backoff
- Support for both streaming and non-streaming modes
- Consistent error handling and logging
- Type-safe parameter handling
"""

import logging
from abc import abstractmethod
from collections.abc import AsyncGenerator
from typing import (
    Protocol,
    runtime_checkable,
    Any,
    Optional,
    Dict,
)

from openai import APIConnectionError, APITimeoutError, AsyncOpenAI
from openai.types.chat import ChatCompletion
from openai.types.chat.chat_completion_chunk import ChatCompletionChunk
from tenacity import (
    retry,
    retry_if_exception_type,
    stop_after_attempt,
    wait_exponential,
)

from .models import DirectLLMParams

# logger = logging.getLogger(__name__)

from framework.enhanced_logger import get_logger

logger = get_logger()

# Define the retry decorator configuration
# Retries 3 times with exponential backoff (1s, 2s, 4s) on connection/timeout errors
retry_decorator = retry(
    stop=stop_after_attempt(3),
    wait=wait_exponential(multiplier=1, min=1, max=10),
    retry=retry_if_exception_type((APIConnectionError, APITimeoutError)),
    reraise=True,  # Re-raise the exception if all retries fail
)

@runtime_checkable
class LLMService(Protocol):
    """Protocol defining the interface for interacting with an LLM."""

    @abstractmethod
    async def create_completion(
        self,
        messages: list[dict],
        model: str,
        temperature: float,
        tools: list[dict] | None = None,
        tool_choice: str = "auto",
        response_format: Optional[Dict[str, str]] = None,
    ) -> ChatCompletion:
        """Create a non-streaming completion."""
        pass

    @abstractmethod
    async def create_stream(
        self,
        messages: list[dict],
        model: str,
        temperature: float,
        tools: list[dict] | None = None,
        tool_choice: str = "auto",
        response_format: Optional[Dict[str, str]] = None,
    ) -> AsyncGenerator[ChatCompletionChunk, None]:
        """Create a streaming completion."""
        pass


class OpenAICompletionService:
    """Implementation of LLMService using the OpenAI API."""
    
    # Class-level constants
    DEFAULT_RETRY_ATTEMPTS = 3
    DEFAULT_RETRY_MULTIPLIER = 1
    DEFAULT_RETRY_MIN = 1
    DEFAULT_RETRY_MAX = 10
    
    def __init__(
        self, 
        client: AsyncOpenAI,
        retry_attempts: int = DEFAULT_RETRY_ATTEMPTS,
        retry_multiplier: int = DEFAULT_RETRY_MULTIPLIER,
        retry_min: int = DEFAULT_RETRY_MIN,
        retry_max: int = DEFAULT_RETRY_MAX,
    ):
        if not isinstance(client, AsyncOpenAI):
            raise TypeError("OpenAICompletionService requires an instance of openai.AsyncOpenAI")
        
        self.client = client
        self.retry_decorator = retry(
            stop=stop_after_attempt(retry_attempts),
            wait=wait_exponential(
                multiplier=retry_multiplier,
                min=retry_min,
                max=retry_max
            ),
            retry=retry_if_exception_type((APIConnectionError, APITimeoutError)),
            reraise=True,
        )
        logger.info("OpenAICompletionService initialized with custom retry configuration")

    def _prepare_llm_params(
        self,
        messages: list[dict],
        model: str,
        temperature: float,
        stream: bool,
        tools: Optional[list[dict]] = None,
        tool_choice: str = "auto",
        response_format: Optional[Dict[str, str]] = None,
    ) -> DirectLLMParams:
        """Prepare parameters for LLM request."""
        return DirectLLMParams(
            model=model,
            temperature=temperature,
            messages=messages,
            stream=stream,
            tools=tools,
            tool_choice=tool_choice,
            response_format=response_format,
        )

    def _handle_llm_error(self, operation: str, error: Exception) -> None:
        """Handle LLM operation errors consistently."""
        logger.warning(
            f"Attempt failed for {operation} due to: {error}",
            extra={"operation": operation, "error_type": type(error).__name__}
        )
        raise

    @retry_decorator
    async def create_completion(
        self,
        messages: list[dict],
        model: str,
        temperature: float,
        tools: Optional[list[dict]] = None,
        tool_choice: str = "auto",
        response_format: Optional[Dict[str, str]] = None,
    ) -> ChatCompletion:
        """Initiates a non-streaming chat completion request."""
        params = self._prepare_llm_params(
            messages=messages,
            model=model,
            temperature=temperature,
            stream=False,
            tools=tools,
            tool_choice=tool_choice,
            response_format=response_format,
        )
        
        api_call_params = params.model_dump(exclude_none=True)

        if "tools" not in api_call_params or api_call_params["tools"] is None:
            api_call_params.pop("tool_choice", None)
            api_call_params.pop("tools", None)

        logger.debug(f"Creating completion with API call params: {api_call_params}")
        try:
            completion = await self.client.chat.completions.create(**api_call_params)
            logger.debug("Successfully created completion")
            return completion
        except (APIConnectionError, APITimeoutError) as e:
            self._handle_llm_error("create_completion", e)

    @retry_decorator
    async def create_stream(
        self,
        messages: list[dict],
        model: str,
        temperature: float,
        tools: Optional[list[dict]] = None,
        tool_choice: str = "auto",
        response_format: Optional[Dict[str, str]] = None,
    ) -> AsyncGenerator[ChatCompletionChunk, None]:
        """Initiates a streaming chat completion request."""
        params = self._prepare_llm_params(
            messages=messages,
            model=model,
            temperature=temperature,
            stream=True,
            tools=tools,
            tool_choice=tool_choice,
            response_format=response_format,
        )

        api_call_params = params.model_dump(exclude_none=True)

        if "tools" not in api_call_params or api_call_params["tools"] is None:
            api_call_params.pop("tool_choice", None)
            api_call_params.pop("tools", None)
        
        logger.debug(f"Creating stream with API call params: {api_call_params}")
        try:
            stream = await self.client.chat.completions.create(**api_call_params)
            logger.debug("Successfully created stream")
            async for chunk in stream:
                yield chunk
        except (APIConnectionError, APITimeoutError) as e:
            self._handle_llm_error("create_stream", e)
