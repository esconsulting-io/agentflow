"""
Centralized registry of model specifications including context lengths and reasoning capabilities.
"""

from dataclasses import dataclass
from enum import Enum
from typing import Any
import litellm

from config.settings import DEFAULT_AGENT_LLM_MODEL

VISION_PATTERNS: tuple[str, ...] = (
    "gpt-4o",
    "gpt-4-turbo",
    "gpt-4-vision",
    "o3",
    "gpt-4.1",
    "gpt-4.5",
    "gpt-5",
    "grok-",  # All Grok models support vision
    "claude-3",  # Claude 3 series
    "claude-sonnet-4",
    "claude-opus-4",
    "gemini-pro-vision",
    "gemini-1.5",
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
    # OpenAI Models
    "gpt-4o": ModelSpec("GPT-4o", 128000, "openai", "OpenAI's most capable multimodal model"),
    "openai/gpt-4o": ModelSpec(
        "GPT-4o",
        128000,
        "openai",
        "OpenAI's most capable multimodal model",
        cost_per_1k_tokens={"input": 0.005, "output": 0.015},
        max_tokens=4096,
    ),
    "gpt-4o-mini": ModelSpec("GPT-4o mini", 128000, "openai", "Faster and more affordable"),
    "openai/gpt-4o-mini": ModelSpec(
        "GPT-4o mini",
        128000,
        "openai",
        "Faster and more affordable",
        cost_per_1k_tokens={"input": 0.00015, "output": 0.0006},
        max_tokens=16384,
    ),
    "gpt-4-turbo": ModelSpec("GPT-4 Turbo", 128000, "openai", "High-performance model with large context"),
    "openai/gpt-4-turbo": ModelSpec(
        "GPT-4 Turbo",
        128000,
        "openai",
        "High-performance model with large context",
        cost_per_1k_tokens={"input": 0.01, "output": 0.03},
        max_tokens=4096,
    ),
    "gpt-4": ModelSpec("GPT-4", 8192, "openai", "Reliable and powerful reasoning"),
    "openai/gpt-4": ModelSpec(
        "GPT-4",
        8192,
        "openai",
        "Reliable and powerful reasoning",
        cost_per_1k_tokens={"input": 0.03, "output": 0.06},
        max_tokens=4096,
    ),
    "gpt-3.5-turbo": ModelSpec("GPT-3.5 Turbo", 16385, "openai", "Fast and efficient"),
    "openai/gpt-3.5-turbo": ModelSpec(
        "GPT-3.5 Turbo",
        16385,
        "openai",
        "Fast and efficient",
        cost_per_1k_tokens={"input": 0.0005, "output": 0.0015},
        max_tokens=4096,
    ),
    "gpt-4-turbo-preview": ModelSpec("GPT-4 Turbo Preview", 128000, "openai", "Preview version of GPT-4 Turbo"),
    "openai/gpt-4-turbo-preview": ModelSpec("GPT-4 Turbo Preview", 128000, "openai", "Preview version of GPT-4 Turbo"),
    "gpt-4-vision-preview": ModelSpec("GPT-4V", 128000, "openai", "Multimodal GPT-4 with vision"),
    "openai/gpt-4-vision-preview": ModelSpec("GPT-4V", 128000, "openai", "Multimodal GPT-4 with vision"),
    "gpt-3.5-turbo-instruct": ModelSpec("GPT-3.5 Turbo Instruct", 4096, "openai", "Completion model for instructions"),
    "openai/gpt-3.5-turbo-instruct": ModelSpec(
        "GPT-3.5 Turbo Instruct", 4096, "openai", "Completion model for instructions"
    ),
    # OpenAI o-series reasoning models (separate from GPT-5 series)
    # o-series models: support low, medium, high (NOT minimal or none)
    "o1": ModelSpec("o1", 200000, "openai", "OpenAI reasoning model", ["low", "medium", "high"]),
    "openai/o1": ModelSpec("o1", 200000, "openai", "OpenAI reasoning model", ["low", "medium", "high"]),
    "o1-preview": ModelSpec("o1-preview", 128000, "openai", "OpenAI o1 preview model", ["low", "medium", "high"]),
    "openai/o1-preview": ModelSpec("o1-preview", 128000, "openai", "OpenAI o1 preview model", ["low", "medium", "high"]),
    "o1-mini": ModelSpec("o1-mini", 128000, "openai", "Smaller o1 reasoning model", None),  # Does NOT support reasoning_effort
    "openai/o1-mini": ModelSpec("o1-mini", 128000, "openai", "Smaller o1 reasoning model", None),  # Does NOT support reasoning_effort
    "o3": ModelSpec("o3", 200000, "openai", "Advanced o-series reasoning model", ["low", "medium", "high"], default_temperature=1.0, min_temperature=1.0, max_temperature=1.0),
    "openai/o3": ModelSpec("o3", 200000, "openai", "Advanced o-series reasoning model", ["low", "medium", "high"], default_temperature=1.0, min_temperature=1.0, max_temperature=1.0),
    "o4-mini": ModelSpec(
        "o4-mini",
        200000,
        "openai",
        "Smaller o4 reasoning model",
        ["low", "medium", "high"],
    ),
    "openai/o4-mini": ModelSpec(
        "o4-mini",
        200000,
        "openai",
        "Smaller o4 reasoning model",
        ["low", "medium", "high"],
    ),
    "o3-mini": ModelSpec("o3-mini", 200000, "openai", "Smaller o3 model", ["low", "medium", "high"]),
    "openai/o3-mini": ModelSpec("o3-mini", 200000, "openai", "Smaller o3 model", ["low", "medium", "high"]),
    "gpt-4.1": ModelSpec("GPT-4.1", 400000, "openai", "Enhanced GPT-4 model"),
    "openai/gpt-4.1": ModelSpec("GPT-4.1", 400000, "openai", "Enhanced GPT-4 model"),
    "gpt-4.1-mini": ModelSpec("GPT-4.1 Mini", 400000, "openai", "Smaller GPT-4.1 model"),
    "openai/gpt-4.1-mini": ModelSpec("GPT-4.1 Mini", 400000, "openai", "Smaller GPT-4.1 model"),
    "gpt-4.1-nano": ModelSpec("GPT-4.1 Nano", 400000, "openai", "Fastest GPT-4.1 model"),
    "openai/gpt-4.1-nano": ModelSpec("GPT-4.1 Nano", 400000, "openai", "Fastest GPT-4.1 model"),
    "gpt-4.5-preview": ModelSpec("GPT-4.5 Preview", 500000, "openai", "Preview of future GPT-4.5"),
    "openai/gpt-4.5-preview": ModelSpec("GPT-4.5 Preview", 500000, "openai", "Preview of future GPT-4.5"),
    # OpenAI GPT-5 series (separate from o-series)
    # GPT-5: supports minimal, low, medium, high - fixed temperature=1.0
    "gpt-5": ModelSpec("GPT-5", 400000, "openai", "OpenAI's latest flagship model", ["minimal", "low", "medium", "high"], default_temperature=1.0, min_temperature=1.0, max_temperature=1.0),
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
    # GPT-5.1: supports none, low, medium, high (NOT minimal) - fixed temperature=1.0
    "gpt-5.1": ModelSpec("GPT-5.1", 450000, "openai", "Enhanced GPT-5 with improved capabilities", ["none", "low", "medium", "high"], default_temperature=1.0, min_temperature=1.0, max_temperature=1.0),
    "openai/gpt-5.1": ModelSpec(
        "GPT-5.1",
        450000,
        "openai",
        "Enhanced GPT-5 with improved capabilities",
        ["none", "low", "medium", "high"],
        cost_per_1k_tokens={"input": 0.0015, "output": 0.012},
        max_tokens=8192,
        default_temperature=1.0,
        min_temperature=1.0,
        max_temperature=1.0,
    ),
    # GPT-5.2: supports none, low, medium, high, xhigh (NOT minimal) - fixed temperature=1.0
    "gpt-5.2": ModelSpec(
        "GPT-5.2",
        400000,
        "openai",
        "Latest GPT-5 series model",
        ["none", "low", "medium", "high", "xhigh"],
        default_temperature=1.0,
        min_temperature=1.0,
        max_temperature=1.0,
    ),
    "openai/gpt-5.2": ModelSpec(
        "GPT-5.2",
        400000,
        "openai",
        "Latest GPT-5 series model",
        ["none", "low", "medium", "high", "xhigh"],
        cost_per_1k_tokens={"input": 0.00175, "output": 0.014},
        max_tokens=8192,
        default_temperature=1.0,
        min_temperature=1.0,
        max_temperature=1.0,
    ),
    # GPT-5-mini: supports none, minimal, low, medium, high - fixed temperature=1.0
    "gpt-5-mini": ModelSpec("GPT-5 mini", 400000, "openai", "Smaller, cost-optimized GPT-5", ["none", "minimal", "low", "medium", "high"], default_temperature=1.0, min_temperature=1.0, max_temperature=1.0),
    "openai/gpt-5-mini": ModelSpec(
        "GPT-5 mini",
        400000,
        "openai",
        "Smaller, cost-optimized GPT-5",
        ["none", "minimal", "low", "medium", "high"],
        cost_per_1k_tokens={"input": 0.00025, "output": 0.002},
        max_tokens=8192,
        default_temperature=1.0,
        min_temperature=1.0,
        max_temperature=1.0,
    ),
    # GPT-5-nano: supports minimal, low, medium, high (NOT none) - fixed temperature=1.0
    "gpt-5-nano": ModelSpec("GPT-5 nano", 400000, "openai", "Fastest, most efficient GPT-5", ["minimal", "low", "medium", "high"], default_temperature=1.0, min_temperature=1.0, max_temperature=1.0),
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
    # Anthropic Claude Models - default temp 0.7, max 1.0
    "claude-3-5-sonnet-20241022": ModelSpec("Claude 3.5 Sonnet", 200000, "anthropic", "Anthropic's most capable model", default_temperature=0.7, max_temperature=1.0),
    "anthropic/claude-3-5-sonnet-20241022": ModelSpec(
        "Claude 3.5 Sonnet",
        200000,
        "anthropic",
        "Anthropic's most capable model",
        cost_per_1k_tokens={"input": 0.003, "output": 0.015},
        max_tokens=8192,
        default_temperature=0.7,
        max_temperature=1.0,
    ),
    "claude-3-5-haiku-20241022": ModelSpec("Claude 3.5 Haiku", 200000, "anthropic", "Fast and efficient Claude model", default_temperature=0.7, max_temperature=1.0),
    "anthropic/claude-3-5-haiku-20241022": ModelSpec(
        "Claude 3.5 Haiku",
        200000,
        "anthropic",
        "Fast and efficient Claude model",
        cost_per_1k_tokens={"input": 0.25, "output": 1.25},
        max_tokens=8192,
        default_temperature=0.7,
        max_temperature=1.0,
    ),
    "claude-sonnet-4-20250514": ModelSpec("Claude Sonnet 4", 200000, "anthropic", "Latest Claude Sonnet model", default_temperature=0.7, max_temperature=1.0),
    "anthropic/claude-sonnet-4-20250514": ModelSpec(
        "Claude Sonnet 4",
        200000,
        "anthropic",
        "Latest Claude Sonnet model",
        cost_per_1k_tokens={"input": 0.003, "output": 0.015},
        max_tokens=8192,
        default_temperature=0.7,
        max_temperature=1.0,
    ),
    "claude-opus-4-20250522": ModelSpec("Claude Opus 4", 200000, "anthropic", "Claude 4 flagship model", default_temperature=0.7, max_temperature=1.0),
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
    "claude-opus-4.1-20250805": ModelSpec("Claude Opus 4.1", 200000, "anthropic", "Claude 4.1 enhanced model", default_temperature=0.7, max_temperature=1.0),
    "anthropic/claude-opus-4.1-20250805": ModelSpec(
        "Claude Opus 4.1",
        200000,
        "anthropic",
        "Claude 4.1 enhanced model",
        cost_per_1k_tokens={"input": 0.015, "output": 0.075},
        max_tokens=8192,
        default_temperature=0.7,
        max_temperature=1.0,
    ),
    # XAI Grok Models - default temp 0.7, max 1.0
    "grok-beta": ModelSpec("Grok Beta", 100000, "xai", "XAI's conversational AI with real-time knowledge", default_temperature=0.7, max_temperature=1.0),
    "xai/grok-beta": ModelSpec(
        "Grok Beta",
        100000,
        "xai",
        "XAI's conversational AI with real-time knowledge",
        cost_per_1k_tokens={"input": 5.0, "output": 15.0},
        max_tokens=4096,
        default_temperature=0.7,
        max_temperature=1.0,
    ),
    "grok-2": ModelSpec("Grok 2", 128000, "xai", "XAI's improved model with enhanced reasoning", default_temperature=0.7, max_temperature=1.0),
    "xai/grok-2": ModelSpec(
        "Grok 2",
        128000,
        "xai",
        "XAI's improved model with enhanced reasoning",
        cost_per_1k_tokens={"input": 6.0, "output": 18.0},
        max_tokens=8192,
        default_temperature=0.7,
        max_temperature=1.0,
    ),
    "grok-3": ModelSpec("Grok 3", 128000, "xai", "XAI's latest model with advanced capabilities", default_temperature=0.7, max_temperature=1.0),
    "xai/grok-3": ModelSpec(
        "Grok 3",
        128000,
        "xai",
        "XAI's latest model with advanced capabilities",
        cost_per_1k_tokens={"input": 8.0, "output": 24.0},
        max_tokens=8192,
        default_temperature=0.7,
        max_temperature=1.0,
    ),
    "grok-3-beta": ModelSpec("Grok 3 Beta", 128000, "xai", "Beta version of Grok 3 with latest features", default_temperature=0.7, max_temperature=1.0),
    "xai/grok-3-beta": ModelSpec(
        "Grok 3 Beta",
        128000,
        "xai",
        "Beta version of Grok 3 with latest features",
        cost_per_1k_tokens={"input": 8.0, "output": 24.0},
        max_tokens=8192,
        default_temperature=0.7,
        max_temperature=1.0,
    ),
    "grok-3-mini-beta": ModelSpec("Grok 3 Mini Beta", 128000, "xai", "Smaller, more efficient Grok 3 beta", default_temperature=0.7, max_temperature=1.0),
    "xai/grok-3-mini-beta": ModelSpec(
        "Grok 3 Mini Beta",
        128000,
        "xai",
        "Smaller, more efficient Grok 3 beta",
        cost_per_1k_tokens={"input": 4.0, "output": 12.0},
        max_tokens=4096,
        default_temperature=0.7,
        max_temperature=1.0,
    ),
    "grok-4": ModelSpec("Grok 4", 200000, "xai", "XAI's most capable model for complex reasoning", default_temperature=0.7, max_temperature=1.0),
    "xai/grok-4": ModelSpec(
        "Grok 4",
        200000,
        "xai",
        "XAI's most capable model for complex reasoning",
        cost_per_1k_tokens={"input": 10.0, "output": 30.0},
        max_tokens=8192,
        default_temperature=0.7,
        max_temperature=1.0,
    ),
    # Google Gemini Models - default temp 0.7
    "gemini-pro": ModelSpec("Gemini Pro", 32768, "google", "Google's capable generative model", default_temperature=0.7),
    "gemini/gemini-pro": ModelSpec("Gemini Pro", 32768, "google", "Google's capable generative model", default_temperature=0.7),
    "gemini-pro-vision": ModelSpec("Gemini Pro Vision", 32768, "google", "Gemini Pro with vision capabilities", default_temperature=0.7),
    "gemini/gemini-pro-vision": ModelSpec("Gemini Pro Vision", 32768, "google", "Gemini Pro with vision capabilities", default_temperature=0.7),
    "gemini-1.5-pro": ModelSpec("Gemini 1.5 Pro", 2097152, "google", "Google's most capable model", default_temperature=0.7),
    "google/gemini-1.5-pro": ModelSpec("Gemini 1.5 Pro", 2097152, "google", "Google's most capable model", default_temperature=0.7),
    "gemini-1.5-flash": ModelSpec("Gemini 1.5 Flash", 1048576, "google", "Fast and efficient Gemini model", default_temperature=0.7),
    "google/gemini-1.5-flash": ModelSpec("Gemini 1.5 Flash", 1048576, "google", "Fast and efficient Gemini model", default_temperature=0.7),
}


def get_supported_model_ids() -> list[str]:
    """Return provider-qualified model IDs (e.g., 'openai/gpt-4o')."""
    return [key for key in MODEL_REGISTRY.keys() if "/" in key]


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
    
    # If OpenAI model spec explicitly sets supported_reasoning_efforts to None, don't use the parameter
    if spec is not None and spec.supported_reasoning_efforts is None and spec.provider == "openai":
        return None
    
    # If we have a model spec with defined supported efforts, use it
    if spec and spec.supported_reasoning_efforts is not None:
        if effort in spec.supported_reasoning_efforts:
            return effort
        
        # Map to closest supported value
        effort_lower = effort.lower()
        if effort_lower == "minimal":
            # For models that don't support minimal
            if "none" in spec.supported_reasoning_efforts:
                return "none"  # gpt-5.1 style
            elif "low" in spec.supported_reasoning_efforts:
                return "low"  # Other providers
        elif effort_lower == "none":
            # For models that don't support none
            if "minimal" in spec.supported_reasoning_efforts:
                return "minimal"  # gpt-5 style
        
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
