"""
Centralized registry of model specifications including context lengths and reasoning capabilities.
"""

from dataclasses import dataclass
from typing import Any

import litellm

from config.settings import DEFAULT_AGENT_LLM_MODEL


@dataclass
class ModelSpec:
    """
    Model specification including context window, reasoning, and temperature capabilities.
    """

    name: str
    context_window: int
    provider: str
    description: str = ""
    supported_reasoning_efforts: list[str] | None = None
    # Cost per 1k tokens. Canonical source for both the /models UI endpoint
    # and billing (framework.billing.pricing.compute_cost). Keys:
    #   input          — non-cached input tokens
    #   output         — generated output tokens (reasoning billed as output)
    #   cached         — cached-read input tokens (discounted)
    #   cache_write    — cache-creation input tokens (Anthropic bills at 1.25x
    #                    input; other providers price at input rate with no
    #                    premium, and typically report 0 tokens here anyway)
    cost_per_1k_tokens: dict[str, float] | None = None
    # Optional max output token limit (UI hint; model/runtime may enforce differently)
    max_tokens: int | None = None
    # Temperature configuration (set min=max to enforce a fixed temperature)
    default_temperature: float = 0.0
    min_temperature: float = 0.0
    max_temperature: float = 2.0
    # Vision/image input support
    supports_vision: bool = False


# Canonical model registry — one entry per model, keyed by provider-prefixed ID.
# Bare-name aliases (e.g. "gpt-5") are derived automatically below.
_CANONICAL_REGISTRY: dict[str, ModelSpec] = {
    # === OpenAI GPT-5.4 Series ===
    "openai/gpt-5.4": ModelSpec(
        "GPT-5.4",
        1050000,
        "openai",
        "Frontier model for agentic, coding, and professional workflows",
        ["none", "low", "medium", "high", "xhigh"],
        cost_per_1k_tokens={"input": 0.0025, "output": 0.015, "cached": 0.00025, "cache_write": 0.0025},
        max_tokens=128000,
        default_temperature=1.0,
        min_temperature=1.0,
        max_temperature=1.0,
        supports_vision=True,
    ),
    "openai/gpt-5.4-mini": ModelSpec(
        "GPT-5.4 mini",
        400000,
        "openai",
        "Strongest mini model for coding, computer use, and subagents",
        ["none", "low", "medium", "high", "xhigh"],
        cost_per_1k_tokens={"input": 0.00075, "output": 0.0045, "cached": 0.000075, "cache_write": 0.00075},
        max_tokens=128000,
        default_temperature=1.0,
        min_temperature=1.0,
        max_temperature=1.0,
        supports_vision=True,
    ),
    "openai/gpt-5.4-nano": ModelSpec(
        "GPT-5.4 nano",
        400000,
        "openai",
        "Cheapest GPT-5.4-class model for high-volume tasks",
        ["none", "low", "medium", "high", "xhigh"],
        cost_per_1k_tokens={"input": 0.0002, "output": 0.00125, "cached": 0.00002, "cache_write": 0.0002},
        max_tokens=128000,
        default_temperature=1.0,
        min_temperature=1.0,
        max_temperature=1.0,
        supports_vision=True,
    ),
    # === Anthropic Claude 4+ ===
    "anthropic/claude-sonnet-4-20250514": ModelSpec(
        "Claude Sonnet 4",
        200000,
        "anthropic",
        "Claude 4 Sonnet model",
        cost_per_1k_tokens={"input": 0.003, "output": 0.015, "cached": 0.0003, "cache_write": 0.00375},
        max_tokens=8192,
        default_temperature=0.7,
        max_temperature=1.0,
        supports_vision=True,
    ),
    "anthropic/claude-opus-4-20250522": ModelSpec(
        "Claude Opus 4",
        200000,
        "anthropic",
        "Claude 4 flagship model",
        cost_per_1k_tokens={"input": 0.015, "output": 0.075, "cached": 0.0015, "cache_write": 0.01875},
        max_tokens=8192,
        default_temperature=0.7,
        max_temperature=1.0,
        supports_vision=True,
    ),
    "anthropic/claude-opus-4-1-20250805": ModelSpec(
        "Claude Opus 4.1",
        200000,
        "anthropic",
        "Claude 4.1 enhanced model",
        cost_per_1k_tokens={"input": 0.015, "output": 0.075, "cached": 0.0015, "cache_write": 0.01875},
        max_tokens=8192,
        default_temperature=0.7,
        max_temperature=1.0,
        supports_vision=True,
    ),
    "anthropic/claude-opus-4-5-20251015": ModelSpec(
        "Claude Opus 4.5",
        200000,
        "anthropic",
        "Claude 4.5 flagship model",
        cost_per_1k_tokens={"input": 0.005, "output": 0.025, "cached": 0.0005, "cache_write": 0.00625},
        max_tokens=8192,
        default_temperature=0.7,
        max_temperature=1.0,
        supports_vision=True,
    ),
    "anthropic/claude-opus-4-6": ModelSpec(
        "Claude Opus 4.6",
        200000,
        "anthropic",
        "Anthropic's most intelligent model for agents and coding",
        cost_per_1k_tokens={"input": 0.005, "output": 0.025, "cached": 0.0005, "cache_write": 0.00625},
        max_tokens=8192,
        default_temperature=0.7,
        max_temperature=1.0,
        supports_vision=True,
    ),
    "anthropic/claude-sonnet-4-5-20250929": ModelSpec(
        "Claude Sonnet 4.5",
        200000,
        "anthropic",
        "Claude 4.5 balanced model",
        cost_per_1k_tokens={"input": 0.003, "output": 0.015, "cached": 0.0003, "cache_write": 0.00375},
        max_tokens=8192,
        default_temperature=0.7,
        max_temperature=1.0,
        supports_vision=True,
    ),
    "anthropic/claude-haiku-4-5-20251101": ModelSpec(
        "Claude Haiku 4.5",
        200000,
        "anthropic",
        "Claude 4.5 fast and efficient model",
        cost_per_1k_tokens={"input": 0.001, "output": 0.005, "cached": 0.0001, "cache_write": 0.00125},
        max_tokens=8192,
        default_temperature=0.7,
        max_temperature=1.0,
        supports_vision=True,
    ),
    # === XAI Grok 3+ ===
    "xai/grok-3": ModelSpec(
        "Grok 3",
        131072,
        "xai",
        "XAI's advanced model with strong capabilities",
        cost_per_1k_tokens={"input": 0.003, "output": 0.015, "cached": 0.00075, "cache_write": 0.003},
        max_tokens=8192,
        default_temperature=0.7,
        max_temperature=1.0,
        supports_vision=True,
    ),
    "xai/grok-3-mini": ModelSpec(
        "Grok 3 Mini",
        131072,
        "xai",
        "Smaller, more efficient Grok 3",
        ["low", "high"],
        cost_per_1k_tokens={"input": 0.0003, "output": 0.0005, "cached": 0.000075, "cache_write": 0.0003},
        max_tokens=8192,
        default_temperature=0.7,
        max_temperature=1.0,
        supports_vision=True,
    ),
    "xai/grok-4": ModelSpec(
        "Grok 4",
        256000,
        "xai",
        "XAI's most capable reasoning model",
        cost_per_1k_tokens={"input": 0.003, "output": 0.015, "cached": 0.00075, "cache_write": 0.003},
        max_tokens=8192,
        default_temperature=0.7,
        max_temperature=1.0,
        supports_vision=True,
    ),
    "xai/grok-4-1-fast-reasoning": ModelSpec(
        "Grok 4.1 Fast Reasoning",
        2000000,
        "xai",
        "Fast reasoning model with chain-of-thought for complex problems",
        cost_per_1k_tokens={"input": 0.0002, "output": 0.0005, "cached": 0.00005, "cache_write": 0.0002},
        max_tokens=8192,
        default_temperature=0.7,
        max_temperature=1.0,
        supports_vision=True,
    ),
    "xai/grok-4-1-fast-non-reasoning": ModelSpec(
        "Grok 4.1 Fast",
        2000000,
        "xai",
        "Fast non-reasoning model optimized for speed and tool-calling",
        cost_per_1k_tokens={"input": 0.0002, "output": 0.0005, "cached": 0.00005, "cache_write": 0.0002},
        max_tokens=8192,
        default_temperature=0.7,
        max_temperature=1.0,
        supports_vision=True,
    ),
    # === Google Gemini 2.5+ ===
    "google/gemini-3-pro-preview": ModelSpec(
        "Gemini 3 Pro Preview",
        1048576,
        "google",
        "Google's most powerful model for multimodal understanding",
        cost_per_1k_tokens={"input": 0.002, "output": 0.012, "cached": 0.0005, "cache_write": 0.002},
        max_tokens=8192,
        default_temperature=0.7,
        supports_vision=True,
    ),
    "google/gemini-3-flash-preview": ModelSpec(
        "Gemini 3 Flash Preview",
        1048576,
        "google",
        "Fast Gemini 3 with superior search and grounding",
        cost_per_1k_tokens={"input": 0.0005, "output": 0.003, "cached": 0.000125, "cache_write": 0.0005},
        max_tokens=8192,
        default_temperature=0.7,
        supports_vision=True,
    ),
    "google/gemini-2.5-pro": ModelSpec(
        "Gemini 2.5 Pro",
        1048576,
        "google",
        "Google's state-of-the-art multipurpose model",
        cost_per_1k_tokens={"input": 0.00125, "output": 0.01, "cached": 0.0003125, "cache_write": 0.00125},
        max_tokens=8192,
        default_temperature=0.7,
        supports_vision=True,
    ),
    "google/gemini-2.5-flash": ModelSpec(
        "Gemini 2.5 Flash",
        1048576,
        "google",
        "Hybrid reasoning model with 1M context and thinking budgets",
        cost_per_1k_tokens={"input": 0.0003, "output": 0.0025, "cached": 0.000075, "cache_write": 0.0003},
        max_tokens=8192,
        default_temperature=0.7,
        supports_vision=True,
    ),
    "google/gemini-2.5-flash-lite": ModelSpec(
        "Gemini 2.5 Flash-Lite",
        1048576,
        "google",
        "Most cost-effective Gemini model for scale",
        cost_per_1k_tokens={"input": 0.0001, "output": 0.0004, "cached": 0.000025, "cache_write": 0.0001},
        max_tokens=8192,
        default_temperature=0.7,
        supports_vision=True,
    ),
}

# Build the lookup registry: both "provider/model" and bare "model" keys point to the same ModelSpec.
MODEL_REGISTRY: dict[str, ModelSpec] = {}
for _key, _spec in _CANONICAL_REGISTRY.items():
    MODEL_REGISTRY[_key] = _spec
    _bare = _key.split("/", 1)[1]
    if _bare not in MODEL_REGISTRY:
        MODEL_REGISTRY[_bare] = _spec


def get_supported_model_ids() -> list[str]:
    """Return provider-qualified model IDs (e.g., 'openai/gpt-4o')."""
    return [key for key in MODEL_REGISTRY if "/" in key]


def is_supported_model(model: object) -> bool:
    """True iff model is a non-empty provider-qualified string and is in MODEL_REGISTRY."""
    if not isinstance(model, str):
        return False
    if not model or model != model.strip():
        return False
    if "/" not in model:
        return False
    return model in MODEL_REGISTRY


def supports_vision(model: str) -> bool:
    """Check if a model supports vision/image input via the model registry."""
    spec = get_model_spec(model)
    return spec.supports_vision if spec else False


def get_model_context_window(model: str) -> int | None:
    """Get the context window size for a given model.

    Delegates to get_model_spec for lookup; returns None if model not found.
    """
    spec = get_model_spec(model)
    return spec.context_window if spec else None


def get_model_spec(model: str) -> ModelSpec | None:
    """
    Get the full model specification for a given model.

    Args:
        model: Model identifier

    Returns:
        ModelSpec object or None if model not found
    """
    # Try exact match (handles both "provider/model" and bare "model" keys)
    spec = MODEL_REGISTRY.get(model)
    if spec:
        return spec

    # If provider-prefixed, try bare name
    if "/" in model:
        return MODEL_REGISTRY.get(model.split("/", 1)[1])

    return None


def normalize_temperature_for_model(model: str, temperature: float | None) -> float:
    """
    Normalize temperature value based on model-specific requirements.

    Args:
        model: Model identifier
        temperature: Requested temperature (or None for default)

    Returns:
        Normalized temperature value appropriate for the model
    """
    spec = get_model_spec(model)

    # If no spec found, use provided temperature or 0.0 as default
    if spec is None:
        return temperature if temperature is not None else 0.0

    # If no temperature provided, use model default
    if temperature is None:
        return spec.default_temperature

    # Clamp to model's valid range (if min==max, this enforces a fixed temperature)
    return max(spec.min_temperature, min(spec.max_temperature, temperature))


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
        tokens_used = litellm.token_counter(  # type: ignore[attr-defined]
            model=target_model, messages=messages
        )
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


def map_reasoning_effort_for_model(effort: str | None, model: str) -> str | None:
    """
    Validate reasoning effort against model capabilities.

    Returns the effort unchanged if supported, None if the model doesn't
    accept reasoning_effort at all, or raises ValueError on mismatch.
    """
    if effort is None:
        return None

    normalized_model = model
    if "/" in model:
        spec = MODEL_REGISTRY.get(model)
        if not spec:
            normalized_model = model.split("/", 1)[1]
            spec = MODEL_REGISTRY.get(normalized_model)
    else:
        spec = MODEL_REGISTRY.get(model)

    if spec is not None and spec.supported_reasoning_efforts is None and spec.provider in ("openai", "xai"):
        return None

    if spec and spec.supported_reasoning_efforts is not None:
        if effort in spec.supported_reasoning_efforts:
            return effort
        raise ValueError(
            f"reasoning_effort='{effort}' is not supported by model '{model}'. "
            f"Supported values: {spec.supported_reasoning_efforts}"
        )

    # Unknown model — don't send reasoning_effort to avoid provider errors.
    return None
