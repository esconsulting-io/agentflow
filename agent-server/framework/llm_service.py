import logging
from typing import Dict, List, Any, Optional, Protocol, AsyncGenerator
from abc import abstractmethod
from openai import AsyncOpenAI
from openai.types.chat import ChatCompletionMessage, ChatCompletion
from openai.types.chat.chat_completion_chunk import ChatCompletionChunk
from typing import runtime_checkable

logger = logging.getLogger(__name__)

@runtime_checkable
class LLMService(Protocol):
    """Protocol defining the interface for interacting with an LLM."""

    @abstractmethod
    async def create_completion(
        self, messages: List[Dict], model: str, temperature: float, 
        tools: Optional[List[Dict]] = None, tool_choice: str = "auto"
    ) -> ChatCompletion: # Return the full completion object
        """Create a non-streaming completion."""
        ...

    @abstractmethod
    async def create_stream(
        self, messages: List[Dict], model: str, temperature: float,
        tools: Optional[List[Dict]] = None, tool_choice: str = "auto"
    ) -> AsyncGenerator[ChatCompletionChunk, None]:
        """Create a streaming completion."""
        ...

class OpenAICompletionService:
    """Implementation of LLMService using the OpenAI API."""
    def __init__(self, client: AsyncOpenAI):
        if not isinstance(client, AsyncOpenAI):
            raise TypeError("OpenAICompletionService requires an instance of openai.AsyncOpenAI")
        self.client = client
        logger.info("OpenAICompletionService initialized.")

    async def create_completion(
        self, messages: List[Dict], model: str, temperature: float,
        tools: Optional[List[Dict]] = None, tool_choice: str = "auto"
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
        # The OpenAI client's create method returns a ChatCompletion object directly
        completion = await self.client.chat.completions.create(**llm_params)
        return completion

    async def create_stream(
        self, messages: List[Dict], model: str, temperature: float,
        tools: Optional[List[Dict]] = None, tool_choice: str = "auto"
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
        # The OpenAI client's create method returns the async generator for stream=True
        stream = await self.client.chat.completions.create(**llm_params)
        async for chunk in stream:
             yield chunk 