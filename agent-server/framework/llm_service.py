import logging
from abc import abstractmethod
from collections.abc import AsyncGenerator
from typing import (
    Protocol,
    runtime_checkable,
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

logger = logging.getLogger(__name__)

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
    ) -> ChatCompletion:  # Return the full completion object
        """Create a non-streaming completion."""
        ...

    @abstractmethod
    async def create_stream(
        self,
        messages: list[dict],
        model: str,
        temperature: float,
        tools: list[dict] | None = None,
        tool_choice: str = "auto",
    ) -> AsyncGenerator[ChatCompletionChunk, None]:
        """Create a streaming completion."""
        ...


class OpenAICompletionService:
    """Implementation of LLMService using the OpenAI API."""

    def __init__(self, client: AsyncOpenAI):
        if not isinstance(client, AsyncOpenAI):
            raise TypeError(
                "OpenAICompletionService requires an instance of openai.AsyncOpenAI"
            )
        self.client = client
        logger.info("OpenAICompletionService initialized.")

    @retry_decorator
    async def create_completion(
        self,
        messages: list[dict],
        model: str,
        temperature: float,
        tools: list[dict] | None = None,
        tool_choice: str = "auto",
    ) -> ChatCompletion:
        """Initiates a non-streaming chat completion request."""
        llm_params = {
            "model": model,
            "temperature": temperature,
            "messages": messages,
            "stream": False,
        }
        if tools:
            llm_params["tools"] = tools
            llm_params["tool_choice"] = tool_choice

        logger.debug(f"Creating completion with params: {llm_params}")
        try:
            # The OpenAI client's create method returns a ChatCompletion object directly
            completion = await self.client.chat.completions.create(**llm_params)
            return completion
        except (APIConnectionError, APITimeoutError) as e:
            logger.warning(f"Attempt failed for create_completion due to: {e}")
            raise  # Re-raise the exception for tenacity to handle retries

    @retry_decorator
    async def create_stream(
        self,
        messages: list[dict],
        model: str,
        temperature: float,
        tools: list[dict] | None = None,
        tool_choice: str = "auto",
    ) -> AsyncGenerator[ChatCompletionChunk, None]:
        """Initiates a streaming chat completion request."""
        llm_params = {
            "model": model,
            "temperature": temperature,
            "messages": messages,
            "stream": True,
        }
        if tools:
            llm_params["tools"] = tools
            llm_params["tool_choice"] = tool_choice

        logger.debug(f"Creating stream with params: {llm_params}")
        try:
            # The OpenAI client's create method returns the async generator for stream=True
            stream = await self.client.chat.completions.create(**llm_params)
            # We return the stream generator directly; tenacity handles retries before this point
            # if the create call fails. If create succeeds, we iterate.
            async for chunk in stream:
                yield chunk
        except (APIConnectionError, APITimeoutError) as e:
            logger.warning(f"Attempt failed for create_stream due to: {e}")
            raise  # Re-raise the exception for tenacity to handle retries
        # No need for explicit yield inside the except block for streams
