"""
Model registry with context window definitions.
Centralized registry of model specifications including context lengths.
"""

from dataclasses import dataclass
from typing import Any

import litellm

from config.settings import DEFAULT_AGENT_LLM_MODEL


@dataclass
class ModelSpec:
    """Model specification including context window."""

    name: str
    context_window: int
    provider: str
    description: str = ""


# Model registry with context window sizes
# Based on known model specifications as of 2024
MODEL_REGISTRY: dict[str, ModelSpec] = {
    # OpenAI Models
    "gpt-4o": ModelSpec("GPT-4o", 128000, "openai", "OpenAI's most capable multimodal model"),
    "openai/gpt-4o": ModelSpec("GPT-4o", 128000, "openai", "OpenAI's most capable multimodal model"),
    "gpt-4o-mini": ModelSpec("GPT-4o mini", 128000, "openai", "Faster and more affordable"),
    "openai/gpt-4o-mini": ModelSpec("GPT-4o mini", 128000, "openai", "Faster and more affordable"),
    "gpt-4-turbo": ModelSpec("GPT-4 Turbo", 128000, "openai", "High-performance model with large context"),
    "openai/gpt-4-turbo": ModelSpec("GPT-4 Turbo", 128000, "openai", "High-performance model with large context"),
    "gpt-4": ModelSpec("GPT-4", 8192, "openai", "Reliable and powerful reasoning"),
    "openai/gpt-4": ModelSpec("GPT-4", 8192, "openai", "Reliable and powerful reasoning"),
    "gpt-3.5-turbo": ModelSpec("GPT-3.5 Turbo", 16385, "openai", "Fast and efficient"),
    "openai/gpt-3.5-turbo": ModelSpec("GPT-3.5 Turbo", 16385, "openai", "Fast and efficient"),
    "gpt-4-turbo-preview": ModelSpec("GPT-4 Turbo Preview", 128000, "openai", "Preview version of GPT-4 Turbo"),
    "openai/gpt-4-turbo-preview": ModelSpec("GPT-4 Turbo Preview", 128000, "openai", "Preview version of GPT-4 Turbo"),
    "gpt-4-vision-preview": ModelSpec("GPT-4V", 128000, "openai", "Multimodal GPT-4 with vision"),
    "openai/gpt-4-vision-preview": ModelSpec("GPT-4V", 128000, "openai", "Multimodal GPT-4 with vision"),
    "gpt-3.5-turbo-instruct": ModelSpec("GPT-3.5 Turbo Instruct", 4096, "openai", "Completion model for instructions"),
    "openai/gpt-3.5-turbo-instruct": ModelSpec(
        "GPT-3.5 Turbo Instruct", 4096, "openai", "Completion model for instructions"
    ),
    "gpt-o3": ModelSpec("GPT-o3", 200000, "openai", "OpenAI's most advanced reasoning model"),
    "openai/gpt-o3": ModelSpec("GPT-o3", 200000, "openai", "OpenAI's most advanced reasoning model"),
    "o3": ModelSpec("o3", 200000, "openai", "OpenAI's most advanced reasoning model"),
    "openai/o3": ModelSpec("o3", 200000, "openai", "OpenAI's most advanced reasoning model"),
    "o4-mini": ModelSpec("o4-mini", 400000, "openai", "Smaller version of future o4 model"),
    "openai/o4-mini": ModelSpec("o4-mini", 400000, "openai", "Smaller version of future o4 model"),
    "gpt-4.1": ModelSpec("GPT-4.1", 400000, "openai", "Enhanced GPT-4 model"),
    "openai/gpt-4.1": ModelSpec("GPT-4.1", 400000, "openai", "Enhanced GPT-4 model"),
    "gpt-4.1-mini": ModelSpec("GPT-4.1 Mini", 400000, "openai", "Smaller GPT-4.1 model"),
    "openai/gpt-4.1-mini": ModelSpec("GPT-4.1 Mini", 400000, "openai", "Smaller GPT-4.1 model"),
    "gpt-4.1-nano": ModelSpec("GPT-4.1 Nano", 400000, "openai", "Fastest GPT-4.1 model"),
    "openai/gpt-4.1-nano": ModelSpec("GPT-4.1 Nano", 400000, "openai", "Fastest GPT-4.1 model"),
    "gpt-4.5-preview": ModelSpec("GPT-4.5 Preview", 500000, "openai", "Preview of future GPT-4.5"),
    "openai/gpt-4.5-preview": ModelSpec("GPT-4.5 Preview", 500000, "openai", "Preview of future GPT-4.5"),
    # OpenAI GPT-5 series
    "gpt-5": ModelSpec("GPT-5", 400000, "openai", "OpenAI's latest flagship model"),
    "openai/gpt-5": ModelSpec("GPT-5", 400000, "openai", "OpenAI's latest flagship model"),
    "openai/responses/gpt-5": ModelSpec("GPT-5", 400000, "openai", "OpenAI's latest flagship model (Responses API)"),
    "gpt-5-mini": ModelSpec("GPT-5 mini", 400000, "openai", "Smaller, cost-optimized GPT-5"),
    "openai/gpt-5-mini": ModelSpec("GPT-5 mini", 400000, "openai", "Smaller, cost-optimized GPT-5"),
    "openai/responses/gpt-5-mini": ModelSpec("GPT-5 mini", 400000, "openai", "GPT-5 mini (Responses API - clean reasoning)"),
    "gpt-5-nano": ModelSpec("GPT-5 nano", 400000, "openai", "Fastest, most efficient GPT-5"),
    "openai/gpt-5-nano": ModelSpec("GPT-5 nano", 400000, "openai", "Fastest, most efficient GPT-5"),
    "openai/responses/gpt-5-nano": ModelSpec("GPT-5 nano", 400000, "openai", "GPT-5 nano (Responses API - clean reasoning)"),
    # Anthropic Claude Models
    "claude-3-5-sonnet-20241022": ModelSpec("Claude 3.5 Sonnet", 200000, "anthropic", "Anthropic's most capable model"),
    "anthropic/claude-3-5-sonnet-20241022": ModelSpec(
        "Claude 3.5 Sonnet", 200000, "anthropic", "Anthropic's most capable model"
    ),
    "claude-3-5-haiku-20241022": ModelSpec("Claude 3.5 Haiku", 200000, "anthropic", "Fast and efficient Claude model"),
    "anthropic/claude-3-5-haiku-20241022": ModelSpec(
        "Claude 3.5 Haiku", 200000, "anthropic", "Fast and efficient Claude model"
    ),
    "claude-sonnet-4-20250514": ModelSpec("Claude Sonnet 4", 200000, "anthropic", "Latest Claude Sonnet model"),
    "anthropic/claude-sonnet-4-20250514": ModelSpec(
        "Claude Sonnet 4", 200000, "anthropic", "Latest Claude Sonnet model"
    ),
    "claude-opus-4-20250522": ModelSpec("Claude Opus 4", 200000, "anthropic", "Claude 4 flagship model"),
    "anthropic/claude-opus-4-20250522": ModelSpec("Claude Opus 4", 200000, "anthropic", "Claude 4 flagship model"),
    "claude-opus-4.1-20250805": ModelSpec("Claude Opus 4.1", 200000, "anthropic", "Claude 4.1 enhanced model"),
    "anthropic/claude-opus-4.1-20250805": ModelSpec(
        "Claude Opus 4.1", 200000, "anthropic", "Claude 4.1 enhanced model"
    ),
    # XAI Grok Models
    "grok-beta": ModelSpec("Grok Beta", 100000, "xai", "XAI's conversational AI with real-time knowledge"),
    "xai/grok-beta": ModelSpec("Grok Beta", 100000, "xai", "XAI's conversational AI with real-time knowledge"),
    "grok-2": ModelSpec("Grok 2", 128000, "xai", "XAI's improved model with enhanced reasoning"),
    "xai/grok-2": ModelSpec("Grok 2", 128000, "xai", "XAI's improved model with enhanced reasoning"),
    "grok-3": ModelSpec("Grok 3", 128000, "xai", "XAI's latest model with advanced capabilities"),
    "xai/grok-3": ModelSpec("Grok 3", 128000, "xai", "XAI's latest model with advanced capabilities"),
    "grok-3-beta": ModelSpec("Grok 3 Beta", 128000, "xai", "Beta version of Grok 3 with latest features"),
    "xai/grok-3-beta": ModelSpec("Grok 3 Beta", 128000, "xai", "Beta version of Grok 3 with latest features"),
    "grok-3-mini-beta": ModelSpec("Grok 3 Mini Beta", 128000, "xai", "Smaller, more efficient Grok 3 beta"),
    "xai/grok-3-mini-beta": ModelSpec("Grok 3 Mini Beta", 128000, "xai", "Smaller, more efficient Grok 3 beta"),
    "grok-4": ModelSpec("Grok 4", 200000, "xai", "XAI's most capable model for complex reasoning"),
    "xai/grok-4": ModelSpec("Grok 4", 200000, "xai", "XAI's most capable model for complex reasoning"),
    # Google Gemini Models
    "gemini-pro": ModelSpec("Gemini Pro", 32768, "google", "Google's capable generative model"),
    "gemini/gemini-pro": ModelSpec("Gemini Pro", 32768, "google", "Google's capable generative model"),
    "gemini-pro-vision": ModelSpec("Gemini Pro Vision", 32768, "google", "Gemini Pro with vision capabilities"),
    "gemini/gemini-pro-vision": ModelSpec("Gemini Pro Vision", 32768, "google", "Gemini Pro with vision capabilities"),
    "gemini-1.5-pro": ModelSpec("Gemini 1.5 Pro", 2097152, "google", "Google's most capable model"),
    "google/gemini-1.5-pro": ModelSpec("Gemini 1.5 Pro", 2097152, "google", "Google's most capable model"),
    "gemini-1.5-flash": ModelSpec("Gemini 1.5 Flash", 1048576, "google", "Fast and efficient Gemini model"),
    "google/gemini-1.5-flash": ModelSpec("Gemini 1.5 Flash", 1048576, "google", "Fast and efficient Gemini model"),
    # Meta Llama Models
    "llama-3.1-70b": ModelSpec("Llama 3.1 70B", 131072, "meta", "Meta's powerful open model"),
    "meta/llama-3.1-70b": ModelSpec("Llama 3.1 70B", 131072, "meta", "Meta's powerful open model"),
    "llama-3.1-8b": ModelSpec("Llama 3.1 8B", 131072, "meta", "Meta's efficient open model"),
    "meta/llama-3.1-8b": ModelSpec("Llama 3.1 8B", 131072, "meta", "Meta's efficient open model"),
    # High-Speed Provider Models
    "llama2-70b-4096": ModelSpec("Llama 2 70B", 4096, "groq", "Meta's Llama 2 70B on Groq"),
    "groq/llama2-70b-4096": ModelSpec("Llama 2 70B", 4096, "groq", "Meta's Llama 2 70B on Groq"),
    "mixtral-8x7b-32768": ModelSpec("Mixtral 8x7B", 32768, "groq", "Mistral's Mixtral 8x7B on Groq"),
    "groq/mixtral-8x7b-32768": ModelSpec("Mixtral 8x7B", 32768, "groq", "Mistral's Mixtral 8x7B on Groq"),
    "llama-2-70b-chat": ModelSpec(
        "Llama 2 70B Chat",
        4096,
        "together_ai",
        "Meta's Llama 2 70B Chat on Together AI",
    ),
    "together_ai/llama-2-70b-chat": ModelSpec(
        "Llama 2 70B Chat",
        4096,
        "together_ai",
        "Meta's Llama 2 70B Chat on Together AI",
    ),
    # Local Models (Ollama)
    "llama2": ModelSpec("Llama 2", 4096, "ollama", "Local Llama 2 model"),
    "ollama/llama2": ModelSpec("Llama 2", 4096, "ollama", "Local Llama 2 model"),
    "codellama": ModelSpec("Code Llama", 16384, "ollama", "Local Code Llama model"),
    "ollama/codellama": ModelSpec("Code Llama", 16384, "ollama", "Local Code Llama model"),
    "mistral": ModelSpec("Mistral", 32768, "ollama", "Local Mistral model"),
    "ollama/mistral": ModelSpec("Mistral", 32768, "ollama", "Local Mistral model"),
}


def get_model_context_window(model: str) -> int | None:
    """
    Get the context window size for a given model.

    Args:
        model: Model identifier (e.g., "gpt-4o", "openai/gpt-4o")

    Returns:
        Context window size in tokens, or None if model not found
    """
    # Try exact match first
    spec = MODEL_REGISTRY.get(model)
    if spec:
        return spec.context_window

    # Try normalized lookup (remove provider prefix)
    if "/" in model:
        normalized = model.split("/", 1)[1]
        spec = MODEL_REGISTRY.get(normalized)
        if spec:
            return spec.context_window

    # Try with provider prefix
    for registry_key in MODEL_REGISTRY:
        if (
            "/" not in registry_key
            and registry_key == model
            or "/" in registry_key
            and registry_key.endswith("/" + model)
        ):
            return MODEL_REGISTRY[registry_key].context_window

    return None


def get_model_spec(model: str) -> ModelSpec | None:
    """
    Get the full model specification for a given model.

    Args:
        model: Model identifier

    Returns:
        ModelSpec object or None if model not found
    """
    return MODEL_REGISTRY.get(model)


def list_supported_models() -> dict[str, ModelSpec]:
    """
    Get all supported models and their specifications.

    Returns:
        Dictionary of model identifiers to ModelSpec objects
    """
    return MODEL_REGISTRY.copy()


def get_context_window_usage(messages: list, model: str | None = None) -> tuple[int, int | None, float | None]:
    """
    Calculate context window usage for a conversation using LiteLLM.

    Args:
        messages: List of message objects for the conversation
        model: Model identifier (defaults to DEFAULT_AGENT_LLM_MODEL)

    Returns:
        Tuple of (tokens_used, context_window_size, usage_percentage)
        context_window_size and usage_percentage will be None if model not found

    Raises:
        RuntimeError: If LiteLLM token counting fails
    """
    if not messages:
        return 0, None, None

    target_model = model or DEFAULT_AGENT_LLM_MODEL

    try:
        tokens_used = litellm.token_counter(model=target_model, messages=messages)
    except Exception as e:
        raise RuntimeError(f"LiteLLM message token counting failed for model '{target_model}': {e}") from e

    context_window = get_model_context_window(target_model)

    if context_window is None:
        return tokens_used, None, None

    usage_percentage = (tokens_used / context_window) * 100.0
    return tokens_used, context_window, usage_percentage


def get_context_info(messages: list, model: str | None = None) -> dict[str, Any]:
    """
    Get comprehensive context window information using LiteLLM.

    Args:
        messages: List of message objects for the conversation
        model: Model identifier (defaults to DEFAULT_AGENT_LLM_MODEL)

    Returns:
        Dictionary with context window usage information

    Raises:
        RuntimeError: If LiteLLM token counting fails
    """
    tokens_used, context_window, usage_percentage = get_context_window_usage(messages, model)

    return {
        "tokens_used": tokens_used,
        "context_window_size": context_window,
        "context_usage_percentage": usage_percentage,
        "model": model or DEFAULT_AGENT_LLM_MODEL,
        "has_context_limit": context_window is not None,
    }
