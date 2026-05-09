"""
Centralized registry of model specifications including context lengths and reasoning capabilities.
"""

from dataclasses import dataclass
from typing import Annotated, Any, Mapping, TypeAlias

import litellm
from pydantic import BeforeValidator, Field

from config.settings import DEFAULT_AGENT_LLM_MODEL
from framework.llm.utils import extract_provider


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
    # Optional alternate rate table for providers with prompt-length pricing tiers.
    # When present, billing switches to these rates if billable input tokens exceed
    # long_context_token_threshold.
    long_context_token_threshold: int | None = None
    long_context_cost_per_1k_tokens: dict[str, float] | None = None
    # Optional max output token limit (UI hint; model/runtime may enforce differently)
    max_tokens: int | None = None
    # Temperature configuration (set min=max to enforce a fixed temperature)
    default_temperature: float = 0.0
    min_temperature: float = 0.0
    max_temperature: float = 2.0
    # Vision/image input support
    supports_vision: bool = False


# LiteLLM route prefixes that map to a different application provider key.
_PROVIDER_ALIASES = {"gemini": "google"}


# Canonical model registry — one entry per model, keyed by provider-prefixed ID.
# Bare-name aliases (e.g. "gpt-5") are derived automatically below.
_CANONICAL_REGISTRY: dict[str, ModelSpec] = {
    # === OpenAI GPT-5.5 / GPT-5.4 Series ===
    "openai/gpt-5.5": ModelSpec(
        "GPT-5.5",
        1050000,
        "openai",
        "OpenAI's best model for agents, coding, and long-context professional work",
        ["none", "low", "medium", "high", "xhigh"],
        cost_per_1k_tokens={"input": 0.005, "output": 0.03, "cached": 0.0005, "cache_write": 0.005},
        long_context_token_threshold=272000,
        long_context_cost_per_1k_tokens={"input": 0.01, "output": 0.045, "cached": 0.001, "cache_write": 0.01},
        max_tokens=128000,
        default_temperature=1.0,
        min_temperature=1.0,
        max_temperature=1.0,
        supports_vision=True,
    ),
    "openai/gpt-5.4": ModelSpec(
        "GPT-5.4",
        1050000,
        "openai",
        "Frontier model for agentic, coding, and professional workflows",
        ["none", "low", "medium", "high", "xhigh"],
        cost_per_1k_tokens={"input": 0.0025, "output": 0.015, "cached": 0.00025, "cache_write": 0.0025},
        long_context_token_threshold=272000,
        long_context_cost_per_1k_tokens={"input": 0.005, "output": 0.0225, "cached": 0.0005, "cache_write": 0.005},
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
    "xai/grok-4.3": ModelSpec(
        "Grok 4.3",
        1000000,
        "xai",
        "xAI's recommended flagship model for agentic tool calling and instruction following",
        ["none", "low", "medium", "high"],
        cost_per_1k_tokens={"input": 0.00125, "output": 0.0025, "cached": 0.0002, "cache_write": 0.00125},
        max_tokens=8192,
        default_temperature=0.7,
        max_temperature=1.0,
    ),
    "xai/grok-4.20": ModelSpec(
        "Grok 4.20",
        2000000,
        "xai",
        "High-context Grok 4.20 reasoning model",
        ["low", "medium", "high"],
        cost_per_1k_tokens={"input": 0.00125, "output": 0.0025, "cached": 0.0002, "cache_write": 0.00125},
        max_tokens=8192,
        default_temperature=0.7,
        max_temperature=1.0,
    ),
    "xai/grok-4.20-0309-reasoning": ModelSpec(
        "Grok 4.20 0309 Reasoning",
        2000000,
        "xai",
        "High-context Grok 4.20 reasoning model pinned to the 0309 release",
        ["low", "medium", "high"],
        cost_per_1k_tokens={"input": 0.00125, "output": 0.0025, "cached": 0.0002, "cache_write": 0.00125},
        max_tokens=8192,
        default_temperature=0.7,
        max_temperature=1.0,
    ),
    "xai/grok-4.20-non-reasoning": ModelSpec(
        "Grok 4.20 Non-Reasoning",
        2000000,
        "xai",
        "High-context Grok 4.20 model optimized for direct non-reasoning responses",
        cost_per_1k_tokens={"input": 0.00125, "output": 0.0025, "cached": 0.0002, "cache_write": 0.00125},
        max_tokens=8192,
        default_temperature=0.7,
        max_temperature=1.0,
    ),
    "xai/grok-4.20-0309-non-reasoning": ModelSpec(
        "Grok 4.20 0309 Non-Reasoning",
        2000000,
        "xai",
        "High-context Grok 4.20 non-reasoning model pinned to the 0309 release",
        cost_per_1k_tokens={"input": 0.00125, "output": 0.0025, "cached": 0.0002, "cache_write": 0.00125},
        max_tokens=8192,
        default_temperature=0.7,
        max_temperature=1.0,
    ),
    "xai/grok-4.20-multi-agent": ModelSpec(
        "Grok 4.20 Multi-Agent",
        2000000,
        "xai",
        "Beta high-context Grok model that coordinates multiple agents for deeper research",
        ["low", "medium", "high", "xhigh"],
        cost_per_1k_tokens={"input": 0.00125, "output": 0.0025, "cached": 0.0002, "cache_write": 0.00125},
        max_tokens=8192,
        default_temperature=0.7,
        max_temperature=1.0,
    ),
    "xai/grok-4.20-multi-agent-0309": ModelSpec(
        "Grok 4.20 Multi-Agent 0309",
        2000000,
        "xai",
        "Beta high-context Grok multi-agent model pinned to the 0309 release",
        ["low", "medium", "high", "xhigh"],
        cost_per_1k_tokens={"input": 0.00125, "output": 0.0025, "cached": 0.0002, "cache_write": 0.00125},
        max_tokens=8192,
        default_temperature=0.7,
        max_temperature=1.0,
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
    "gemini/gemini-3.1-pro-preview": ModelSpec(
        "Gemini 3.1 Pro Preview",
        1048576,
        "google",
        "Google's advanced Gemini 3 model for multimodal reasoning and agentic coding",
        cost_per_1k_tokens={"input": 0.002, "output": 0.012, "cached": 0.0002, "cache_write": 0.002},
        long_context_token_threshold=200000,
        long_context_cost_per_1k_tokens={"input": 0.004, "output": 0.018, "cached": 0.0004, "cache_write": 0.004},
        max_tokens=65536,
        default_temperature=0.7,
        supports_vision=True,
    ),
    "gemini/gemini-3-flash-preview": ModelSpec(
        "Gemini 3 Flash Preview",
        1048576,
        "google",
        "Fast Gemini 3 with superior search and grounding",
        cost_per_1k_tokens={"input": 0.0005, "output": 0.003, "cached": 0.00005, "cache_write": 0.0005},
        max_tokens=65536,
        default_temperature=0.7,
        supports_vision=True,
    ),
    "gemini/gemini-3.1-flash-lite-preview": ModelSpec(
        "Gemini 3.1 Flash-Lite Preview",
        1048576,
        "google",
        "Cost-efficient Gemini 3.1 model for high-volume agentic tasks",
        cost_per_1k_tokens={"input": 0.00025, "output": 0.0015, "cached": 0.000025, "cache_write": 0.00025},
        max_tokens=65536,
        default_temperature=0.7,
        supports_vision=True,
    ),
    "gemini/gemini-2.5-pro": ModelSpec(
        "Gemini 2.5 Pro",
        1048576,
        "google",
        "Google's state-of-the-art multipurpose model",
        cost_per_1k_tokens={"input": 0.00125, "output": 0.01, "cached": 0.000125, "cache_write": 0.00125},
        long_context_token_threshold=200000,
        long_context_cost_per_1k_tokens={
            "input": 0.0025,
            "output": 0.015,
            "cached": 0.00025,
            "cache_write": 0.0025,
        },
        max_tokens=65536,
        default_temperature=0.7,
        supports_vision=True,
    ),
    "gemini/gemini-2.5-flash": ModelSpec(
        "Gemini 2.5 Flash",
        1048576,
        "google",
        "Hybrid reasoning model with 1M context and thinking budgets",
        cost_per_1k_tokens={"input": 0.0003, "output": 0.0025, "cached": 0.00003, "cache_write": 0.0003},
        max_tokens=65536,
        default_temperature=0.7,
        supports_vision=True,
    ),
    "gemini/gemini-2.5-flash-lite": ModelSpec(
        "Gemini 2.5 Flash-Lite",
        1048576,
        "google",
        "Most cost-effective Gemini model for scale",
        cost_per_1k_tokens={"input": 0.0001, "output": 0.0004, "cached": 0.00001, "cache_write": 0.0001},
        max_tokens=65536,
        default_temperature=0.7,
        supports_vision=True,
    ),
}

_SUPPORTED_MODEL_ID_VALUES: tuple[str, ...] = tuple(_CANONICAL_REGISTRY.keys())

# Build the lookup registry: both canonical "provider/model" and bare "model"
# keys point to the same ModelSpec.
MODEL_REGISTRY: dict[str, ModelSpec] = {}
for _key, _spec in _CANONICAL_REGISTRY.items():
    MODEL_REGISTRY[_key] = _spec
    _bare = _key.split("/", 1)[1]
    if _bare not in MODEL_REGISTRY:
        MODEL_REGISTRY[_bare] = _spec


def get_model_provider(model: str, *, default: str | None = "openai") -> str | None:
    """Return the application/provider-key owner for a model.

    For most models this matches the LiteLLM prefix. Gemini is the exception:
    LiteLLM routes through ``gemini/...`` while tenant keys and provider config
    are stored as ``google``.
    """
    spec = get_model_spec(model)
    if spec:
        return spec.provider
    provider = extract_provider(model, default=default)
    return _PROVIDER_ALIASES.get(provider, provider) if provider else provider


def get_supported_model_ids() -> list[str]:
    """Return provider-qualified model IDs (e.g., 'openai/gpt-4o')."""
    return list(_SUPPORTED_MODEL_ID_VALUES)


def is_supported_model(model: object) -> bool:
    """True iff model is a non-empty provider-qualified string and is in MODEL_REGISTRY."""
    if not isinstance(model, str):
        return False
    if not model or model != model.strip():
        return False
    if "/" not in model:
        return False
    return model in _CANONICAL_REGISTRY


def normalize_supported_model_id(
    model: object,
    *,
    field_name: str = "model",
    allow_none: bool = True,
) -> str | None:
    """Normalize and validate a model override against the public model allowlist.

    JSON null should arrive as ``None`` and means "no override" when
    ``allow_none`` is true. The literal strings "null"/"none"/"undefined" are
    invalid model IDs; rejecting them catches client serialization bugs instead
    of silently masking them as defaults.
    """
    if model is None:
        if allow_none:
            return None
        raise ValueError(f"{field_name} is required and must be one of: {', '.join(get_supported_model_ids())}")
    if not isinstance(model, str):
        raise ValueError(
            f"Unsupported {field_name} {model!r}. Supported models: {', '.join(get_supported_model_ids())}"
        )

    normalized = model.strip()
    if is_supported_model(normalized):
        return normalized

    raise ValueError(
        f"Unsupported {field_name} '{normalized}'. Supported models: {', '.join(get_supported_model_ids())}"
    )


def _validate_supported_model_id_for_schema(model: object) -> str:
    normalized = normalize_supported_model_id(model, allow_none=False)
    if normalized is None:
        raise ValueError("model is required")
    return normalized


SupportedModelId: TypeAlias = Annotated[
    str,
    BeforeValidator(_validate_supported_model_id_for_schema),
    Field(json_schema_extra={"enum": list(_SUPPORTED_MODEL_ID_VALUES)}),
]


def normalize_llm_config(
    config: object,
    *,
    field_name: str = "llm_config",
    defaults: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Normalize an LLM config object and validate any model id it contains."""
    if not isinstance(config, dict):
        raise ValueError(f"{field_name} must be an object")

    normalized = {key: value for key, value in config.items() if value is not None}
    if "model" in config:
        normalized["model"] = normalize_supported_model_id(
            config["model"],
            field_name=f"{field_name}.model",
            allow_none=False,
        )

    return {**dict(defaults or {}), **normalized}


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
    # Try exact match (handles canonical provider/model and bare model keys).
    spec = MODEL_REGISTRY.get(model)
    if spec:
        return spec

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
    target_model = model or DEFAULT_AGENT_LLM_MODEL
    tokens_used, context_window, usage_percentage = get_context_window_usage(messages, target_model)

    return {
        "tokens_used": tokens_used,
        "context_window_size": context_window,
        "context_usage_percentage": usage_percentage,
        "model": target_model,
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

    spec = get_model_spec(model)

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
