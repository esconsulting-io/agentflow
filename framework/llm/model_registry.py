"""
Centralized registry of model specifications including context lengths and reasoning capabilities.
"""

from dataclasses import dataclass
from enum import Enum
from typing import Any

import litellm

from config.settings import DEFAULT_AGENT_LLM_MODEL

VISION_PATTERNS: tuple[str, ...] = (
    "gpt-5",  # GPT-5 series supports vision
    "grok-",  # All Grok models support vision
    "claude-sonnet-4",
    "claude-opus-4",
    "claude-haiku-4",
    "gemini-2.5",
    "gemini-3",
)


class ReasoningEffort(str, Enum):
    """
    Reasoning effort levels supported across different models.
    """

    NONE = "none"
    MINIMAL = "minimal"
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    XHIGH = "xhigh"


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
    # Cost per 1k tokens (used by UI to display $/million via * 1000)
    cost_per_1k_tokens: dict[str, float] | None = None
    # Optional max output token limit (UI hint; model/runtime may enforce differently)
    max_tokens: int | None = None
    # Temperature configuration (set min=max to enforce a fixed temperature)
    default_temperature: float = 0.0
    min_temperature: float = 0.0
    max_temperature: float = 2.0


# Model registry with context window sizes
MODEL_REGISTRY: dict[str, ModelSpec] = {
    # ===========================================
    # OpenAI GPT-5 Series (Latest Generation Only)
    # ===========================================
    # GPT-5: supports minimal, low, medium, high - fixed temperature=1.0
    "gpt-5": ModelSpec(
        "GPT-5",
        400000,
        "openai",
        "OpenAI's latest flagship model",
        ["minimal", "low", "medium", "high"],
        default_temperature=1.0,
        min_temperature=1.0,
        max_temperature=1.0,
    ),
    "openai/gpt-5": ModelSpec(
        "GPT-5",
        400000,
        "openai",
        "OpenAI's latest flagship model",
        ["minimal", "low", "medium", "high"],
        cost_per_1k_tokens={"input": 0.00125, "output": 0.01},
        max_tokens=8192,
        default_temperature=1.0,
        min_temperature=1.0,
        max_temperature=1.0,
    ),
    # GPT-5.1: supports low, medium, high (NOT none or minimal) - fixed temperature=1.0
    "gpt-5.1": ModelSpec(
        "GPT-5.1",
        450000,
        "openai",
        "Enhanced GPT-5 with improved capabilities",
        ["low", "medium", "high"],
        default_temperature=1.0,
        min_temperature=1.0,
        max_temperature=1.0,
    ),
    "openai/gpt-5.1": ModelSpec(
        "GPT-5.1",
        450000,
        "openai",
        "Enhanced GPT-5 with improved capabilities",
        ["low", "medium", "high"],
        cost_per_1k_tokens={"input": 0.00125, "output": 0.01},
        max_tokens=8192,
        default_temperature=1.0,
        min_temperature=1.0,
        max_temperature=1.0,
    ),
    # GPT-5.2: supports low, medium, high (NOT none or minimal) - fixed temperature=1.0
    "gpt-5.2": ModelSpec(
        "GPT-5.2",
        400000,
        "openai",
        "Latest GPT-5 series model",
        ["low", "medium", "high"],
        default_temperature=1.0,
        min_temperature=1.0,
        max_temperature=1.0,
    ),
    "openai/gpt-5.2": ModelSpec(
        "GPT-5.2",
        400000,
        "openai",
        "Latest GPT-5 series model",
        ["low", "medium", "high"],
        cost_per_1k_tokens={"input": 0.00175, "output": 0.014},
        max_tokens=8192,
        default_temperature=1.0,
        min_temperature=1.0,
        max_temperature=1.0,
    ),
    # GPT-5-mini: supports minimal, low, medium, high (NOT none) - fixed temperature=1.0
    "gpt-5-mini": ModelSpec(
        "GPT-5 mini",
        400000,
        "openai",
        "Smaller, cost-optimized GPT-5",
        ["minimal", "low", "medium", "high"],
        default_temperature=1.0,
        min_temperature=1.0,
        max_temperature=1.0,
    ),
    "openai/gpt-5-mini": ModelSpec(
        "GPT-5 mini",
        400000,
        "openai",
        "Smaller, cost-optimized GPT-5",
        ["minimal", "low", "medium", "high"],
        cost_per_1k_tokens={"input": 0.00025, "output": 0.002},
        max_tokens=8192,
        default_temperature=1.0,
        min_temperature=1.0,
        max_temperature=1.0,
    ),
    # GPT-5-nano: supports minimal, low, medium, high (NOT none) - fixed temperature=1.0
    "gpt-5-nano": ModelSpec(
        "GPT-5 nano",
        400000,
        "openai",
        "Fastest, most efficient GPT-5",
        ["minimal", "low", "medium", "high"],
        default_temperature=1.0,
        min_temperature=1.0,
        max_temperature=1.0,
    ),
    "openai/gpt-5-nano": ModelSpec(
        "GPT-5 nano",
        400000,
        "openai",
        "Fastest, most efficient GPT-5",
        ["minimal", "low", "medium", "high"],
        cost_per_1k_tokens={"input": 0.00005, "output": 0.0004},
        max_tokens=8192,
        default_temperature=1.0,
        min_temperature=1.0,
        max_temperature=1.0,
    ),
    # GPT-5.4: supports none, low, medium, high, xhigh - fixed temperature=1.0
    "gpt-5.4": ModelSpec(
        "GPT-5.4",
        1050000,
        "openai",
        "Frontier model for agentic, coding, and professional workflows",
        ["none", "low", "medium", "high", "xhigh"],
        default_temperature=1.0,
        min_temperature=1.0,
        max_temperature=1.0,
    ),
    "openai/gpt-5.4": ModelSpec(
        "GPT-5.4",
        1050000,
        "openai",
        "Frontier model for agentic, coding, and professional workflows",
        ["none", "low", "medium", "high", "xhigh"],
        cost_per_1k_tokens={"input": 0.0025, "output": 0.015},
        max_tokens=128000,
        default_temperature=1.0,
        min_temperature=1.0,
        max_temperature=1.0,
    ),
    # GPT-5.4-mini: supports reasoning - fixed temperature=1.0
    "gpt-5.4-mini": ModelSpec(
        "GPT-5.4 mini",
        400000,
        "openai",
        "Strongest mini model for coding, computer use, and subagents",
        ["low", "medium", "high"],
        default_temperature=1.0,
        min_temperature=1.0,
        max_temperature=1.0,
    ),
    "openai/gpt-5.4-mini": ModelSpec(
        "GPT-5.4 mini",
        400000,
        "openai",
        "Strongest mini model for coding, computer use, and subagents",
        ["low", "medium", "high"],
        cost_per_1k_tokens={"input": 0.00075, "output": 0.0045},
        max_tokens=128000,
        default_temperature=1.0,
        min_temperature=1.0,
        max_temperature=1.0,
    ),
    # GPT-5.4-nano: fast, cost-efficient for high-volume tasks - fixed temperature=1.0
    "gpt-5.4-nano": ModelSpec(
        "GPT-5.4 nano",
        400000,
        "openai",
        "Cheapest GPT-5.4-class model for high-volume tasks",
        ["low", "medium", "high"],
        default_temperature=1.0,
        min_temperature=1.0,
        max_temperature=1.0,
    ),
    "openai/gpt-5.4-nano": ModelSpec(
        "GPT-5.4 nano",
        400000,
        "openai",
        "Cheapest GPT-5.4-class model for high-volume tasks",
        ["low", "medium", "high"],
        cost_per_1k_tokens={"input": 0.0002, "output": 0.00125},
        max_tokens=128000,
        default_temperature=1.0,
        min_temperature=1.0,
        max_temperature=1.0,
    ),
    # ===========================================
    # Anthropic Claude 4+ Models (Latest Generation Only)
    # ===========================================
    "claude-sonnet-4-20250514": ModelSpec(
        "Claude Sonnet 4", 200000, "anthropic", "Claude 4 Sonnet model", default_temperature=0.7, max_temperature=1.0
    ),
    "anthropic/claude-sonnet-4-20250514": ModelSpec(
        "Claude Sonnet 4",
        200000,
        "anthropic",
        "Claude 4 Sonnet model",
        cost_per_1k_tokens={"input": 0.003, "output": 0.015},
        max_tokens=8192,
        default_temperature=0.7,
        max_temperature=1.0,
    ),
    "claude-opus-4-20250522": ModelSpec(
        "Claude Opus 4", 200000, "anthropic", "Claude 4 flagship model", default_temperature=0.7, max_temperature=1.0
    ),
    "anthropic/claude-opus-4-20250522": ModelSpec(
        "Claude Opus 4",
        200000,
        "anthropic",
        "Claude 4 flagship model",
        cost_per_1k_tokens={"input": 0.015, "output": 0.075},
        max_tokens=8192,
        default_temperature=0.7,
        max_temperature=1.0,
    ),
    "claude-opus-4-1-20250805": ModelSpec(
        "Claude Opus 4.1",
        200000,
        "anthropic",
        "Claude 4.1 enhanced model",
        default_temperature=0.7,
        max_temperature=1.0,
    ),
    "anthropic/claude-opus-4-1-20250805": ModelSpec(
        "Claude Opus 4.1",
        200000,
        "anthropic",
        "Claude 4.1 enhanced model",
        cost_per_1k_tokens={"input": 0.015, "output": 0.075},
        max_tokens=8192,
        default_temperature=0.7,
        max_temperature=1.0,
    ),
    # Claude 4.5 Series
    "claude-opus-4-5-20251015": ModelSpec(
        "Claude Opus 4.5",
        200000,
        "anthropic",
        "Claude 4.5 flagship model",
        default_temperature=0.7,
        max_temperature=1.0,
    ),
    "anthropic/claude-opus-4-5-20251015": ModelSpec(
        "Claude Opus 4.5",
        200000,
        "anthropic",
        "Claude 4.5 flagship model",
        cost_per_1k_tokens={"input": 0.005, "output": 0.025},
        max_tokens=8192,
        default_temperature=0.7,
        max_temperature=1.0,
    ),
    # Claude 4.6 Series (Latest)
    "claude-opus-4-6": ModelSpec(
        "Claude Opus 4.6",
        200000,
        "anthropic",
        "Anthropic's most intelligent model for agents and coding",
        default_temperature=0.7,
        max_temperature=1.0,
    ),
    "anthropic/claude-opus-4-6": ModelSpec(
        "Claude Opus 4.6",
        200000,
        "anthropic",
        "Anthropic's most intelligent model for agents and coding",
        cost_per_1k_tokens={"input": 0.005, "output": 0.025},
        max_tokens=8192,
        default_temperature=0.7,
        max_temperature=1.0,
    ),
    "claude-sonnet-4-5-20250929": ModelSpec(
        "Claude Sonnet 4.5",
        200000,
        "anthropic",
        "Claude 4.5 balanced model",
        default_temperature=0.7,
        max_temperature=1.0,
    ),
    "anthropic/claude-sonnet-4-5-20250929": ModelSpec(
        "Claude Sonnet 4.5",
        200000,
        "anthropic",
        "Claude 4.5 balanced model",
        cost_per_1k_tokens={"input": 0.003, "output": 0.015},
        max_tokens=8192,
        default_temperature=0.7,
        max_temperature=1.0,
    ),
    "claude-haiku-4-5-20251101": ModelSpec(
        "Claude Haiku 4.5",
        200000,
        "anthropic",
        "Claude 4.5 fast and efficient model",
        default_temperature=0.7,
        max_temperature=1.0,
    ),
    "anthropic/claude-haiku-4-5-20251101": ModelSpec(
        "Claude Haiku 4.5",
        200000,
        "anthropic",
        "Claude 4.5 fast and efficient model",
        cost_per_1k_tokens={"input": 0.001, "output": 0.005},
        max_tokens=8192,
        default_temperature=0.7,
        max_temperature=1.0,
    ),
    # ===========================================
    # XAI Grok 3+ Models (Latest Generation Only)
    # ===========================================
    # Grok 3 series
    "grok-3": ModelSpec(
        "Grok 3",
        131072,
        "xai",
        "XAI's advanced model with strong capabilities",
        default_temperature=0.7,
        max_temperature=1.0,
    ),
    "xai/grok-3": ModelSpec(
        "Grok 3",
        131072,
        "xai",
        "XAI's advanced model with strong capabilities",
        cost_per_1k_tokens={"input": 0.003, "output": 0.015},
        max_tokens=8192,
        default_temperature=0.7,
        max_temperature=1.0,
    ),
    "grok-3-mini": ModelSpec(
        "Grok 3 Mini",
        131072,
        "xai",
        "Smaller, more efficient Grok 3",
        ["low", "high"],
        default_temperature=0.7,
        max_temperature=1.0,
    ),
    "xai/grok-3-mini": ModelSpec(
        "Grok 3 Mini",
        131072,
        "xai",
        "Smaller, more efficient Grok 3",
        ["low", "high"],
        cost_per_1k_tokens={"input": 0.0003, "output": 0.0005},
        max_tokens=8192,
        default_temperature=0.7,
        max_temperature=1.0,
    ),
    # Grok 4 series (reasoning-only model)
    "grok-4": ModelSpec(
        "Grok 4", 256000, "xai", "XAI's most capable reasoning model", default_temperature=0.7, max_temperature=1.0
    ),
    "xai/grok-4": ModelSpec(
        "Grok 4",
        256000,
        "xai",
        "XAI's most capable reasoning model",
        cost_per_1k_tokens={"input": 0.003, "output": 0.015},
        max_tokens=8192,
        default_temperature=0.7,
        max_temperature=1.0,
    ),
    # Grok 4.1 Fast series - 2M context window, optimized for agentic workflows
    "grok-4-1-fast-reasoning": ModelSpec(
        "Grok 4.1 Fast Reasoning",
        2000000,
        "xai",
        "Fast reasoning model with chain-of-thought for complex problems",
        default_temperature=0.7,
        max_temperature=1.0,
    ),
    "xai/grok-4-1-fast-reasoning": ModelSpec(
        "Grok 4.1 Fast Reasoning",
        2000000,
        "xai",
        "Fast reasoning model with chain-of-thought for complex problems",
        cost_per_1k_tokens={"input": 0.0002, "output": 0.0005},
        max_tokens=8192,
        default_temperature=0.7,
        max_temperature=1.0,
    ),
    "grok-4-1-fast-non-reasoning": ModelSpec(
        "Grok 4.1 Fast",
        2000000,
        "xai",
        "Fast non-reasoning model optimized for speed and tool-calling",
        default_temperature=0.7,
        max_temperature=1.0,
    ),
    "xai/grok-4-1-fast-non-reasoning": ModelSpec(
        "Grok 4.1 Fast",
        2000000,
        "xai",
        "Fast non-reasoning model optimized for speed and tool-calling",
        cost_per_1k_tokens={"input": 0.0002, "output": 0.0005},
        max_tokens=8192,
        default_temperature=0.7,
        max_temperature=1.0,
    ),
    # ===========================================
    # Google Gemini 2.5+ Models (Latest Generation Only)
    # ===========================================
    # Gemini 3 Series (Preview)
    "gemini-3-pro-preview": ModelSpec(
        "Gemini 3 Pro Preview",
        1048576,
        "google",
        "Google's most powerful model for multimodal understanding",
        default_temperature=0.7,
    ),
    "google/gemini-3-pro-preview": ModelSpec(
        "Gemini 3 Pro Preview",
        1048576,
        "google",
        "Google's most powerful model for multimodal understanding",
        cost_per_1k_tokens={"input": 0.002, "output": 0.012},
        max_tokens=8192,
        default_temperature=0.7,
    ),
    "gemini-3-flash-preview": ModelSpec(
        "Gemini 3 Flash Preview",
        1048576,
        "google",
        "Fast Gemini 3 with superior search and grounding",
        default_temperature=0.7,
    ),
    "google/gemini-3-flash-preview": ModelSpec(
        "Gemini 3 Flash Preview",
        1048576,
        "google",
        "Fast Gemini 3 with superior search and grounding",
        cost_per_1k_tokens={"input": 0.0005, "output": 0.003},
        max_tokens=8192,
        default_temperature=0.7,
    ),
    # Gemini 2.5 Series
    "gemini-2.5-pro": ModelSpec(
        "Gemini 2.5 Pro", 1048576, "google", "Google's state-of-the-art multipurpose model", default_temperature=0.7
    ),
    "google/gemini-2.5-pro": ModelSpec(
        "Gemini 2.5 Pro",
        1048576,
        "google",
        "Google's state-of-the-art multipurpose model",
        cost_per_1k_tokens={"input": 0.00125, "output": 0.01},
        max_tokens=8192,
        default_temperature=0.7,
    ),
    "gemini-2.5-flash": ModelSpec(
        "Gemini 2.5 Flash",
        1048576,
        "google",
        "Hybrid reasoning model with 1M context and thinking budgets",
        default_temperature=0.7,
    ),
    "google/gemini-2.5-flash": ModelSpec(
        "Gemini 2.5 Flash",
        1048576,
        "google",
        "Hybrid reasoning model with 1M context and thinking budgets",
        cost_per_1k_tokens={"input": 0.0003, "output": 0.0025},
        max_tokens=8192,
        default_temperature=0.7,
    ),
    "gemini-2.5-flash-lite": ModelSpec(
        "Gemini 2.5 Flash-Lite",
        1048576,
        "google",
        "Most cost-effective Gemini model for scale",
        default_temperature=0.7,
    ),
    "google/gemini-2.5-flash-lite": ModelSpec(
        "Gemini 2.5 Flash-Lite",
        1048576,
        "google",
        "Most cost-effective Gemini model for scale",
        cost_per_1k_tokens={"input": 0.0001, "output": 0.0004},
        max_tokens=8192,
        default_temperature=0.7,
    ),
}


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
    """Check if a model supports vision/image input using stable string patterns."""
    model_name = model.split("/")[-1] if "/" in model else model
    return any(pattern in model_name for pattern in VISION_PATTERNS)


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
    # Try exact match first
    spec = MODEL_REGISTRY.get(model)
    if spec:
        return spec

    # Try normalized lookup (remove provider prefix)
    if "/" in model:
        normalized = model.split("/", 1)[1]
        spec = MODEL_REGISTRY.get(normalized)
        if spec:
            return spec

    # Try with provider prefix
    for registry_key in MODEL_REGISTRY:
        if (
            "/" not in registry_key
            and registry_key == model
            or "/" in registry_key
            and registry_key.endswith("/" + model)
        ):
            return MODEL_REGISTRY[registry_key]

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
    Map reasoning effort value to model-compatible value based on model capabilities.
    """
    if effort is None:
        return None

    # Normalize the model identifier for lookup
    normalized_model = model
    if "/" in model:
        # Try with prefix first
        spec = MODEL_REGISTRY.get(model)
        if not spec:
            # Try without prefix
            normalized_model = model.split("/", 1)[1]
            spec = MODEL_REGISTRY.get(normalized_model)
    else:
        spec = MODEL_REGISTRY.get(model)

    # If model spec explicitly sets supported_reasoning_efforts to None, don't use the parameter
    # This applies to OpenAI/xAI models that don't support it (e.g. grok-3, grok-4)
    if spec is not None and spec.supported_reasoning_efforts is None and spec.provider in ("openai", "xai"):
        return None

    # If we have a model spec with defined supported efforts, use it
    if spec and spec.supported_reasoning_efforts is not None:
        if effort in spec.supported_reasoning_efforts:
            return effort

        # Map to closest supported value
        effort_lower = effort.lower()
        if effort_lower == "minimal":
            # For models that don't support minimal, prefer low over none.
            # "low" still does some reasoning; "none" skips it entirely.
            if "low" in spec.supported_reasoning_efforts:
                return "low"
            elif "none" in spec.supported_reasoning_efforts:
                return "none"
        elif effort_lower == "none":
            # For models that don't support none
            if "minimal" in spec.supported_reasoning_efforts:
                return "minimal"
            elif "low" in spec.supported_reasoning_efforts:
                return "low"

        # Default to medium if supported, otherwise return first available
        if "medium" in spec.supported_reasoning_efforts:
            return "medium"
        return spec.supported_reasoning_efforts[0] if spec.supported_reasoning_efforts else None

    # Fallback to provider-based mapping if no model spec found
    provider_prefix = model.split("/")[0] if "/" in model else "unknown"

    if provider_prefix == "openai":
        # Default OpenAI behavior - pass through as-is
        # Most OpenAI models will either support it or ignore it via drop_params
        return effort
    else:
        # Non-OpenAI providers via LiteLLM: map minimal/none to low
        effort_mapping = {
            "minimal": "low",
            "none": "low",
            "low": "low",
            "medium": "medium",
            "high": "high",
        }
        return effort_mapping.get(effort.lower(), "medium")
