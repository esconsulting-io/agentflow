"""Select the chat adapter independently of the shared transport contracts."""

from __future__ import annotations

from agentflow_core.llm.providers.anthropic import AnthropicChatAdapter
from agentflow_core.llm.providers.bedrock import BedrockChatAdapter
from agentflow_core.llm.providers.chat import ChatAdapter
from agentflow_core.llm.providers.openrouter import OpenRouterChatAdapter
from agentflow_core.llm.providers.xai import XAIChatAdapter
from agentflow_core.llm.utils import extract_provider


def chat_adapter_for_model(model: str) -> ChatAdapter:
    """Select the chat transport using the resolved provider, independently of Responses."""

    provider = extract_provider(model)
    if not provider:
        raise ValueError("Chat adapter selection requires a provider-qualified model")
    if provider == "anthropic":
        return AnthropicChatAdapter()
    if provider == "bedrock":
        return BedrockChatAdapter()
    if provider == "xai":
        return XAIChatAdapter()
    if provider == "openrouter":
        return OpenRouterChatAdapter()
    from agentflow_core.llm.providers.litellm_transport import (  # noqa: PLC0415  # LAYER-1[provider-runtime]: native chat adapters must not load the LiteLLM fallback transport
        LiteLLMChatAdapter,
    )

    return LiteLLMChatAdapter()
