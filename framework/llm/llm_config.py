"""The ``llm_config`` schema: its keys, validation, patch application, and generation config."""

from collections.abc import Mapping
from typing import Any, Self

from pydantic import BaseModel, ConfigDict, model_validator

from framework.llm.model_registry import (
    REASONING_EFFORT_VALUES,
    ReasoningEffortValue,
    SupportedModelId,
    get_model_category,
    get_model_spec,
    normalize_supported_model_id,
    supports_top_p,
    validate_model_response_format,
)
from framework.llm.reasoning import (
    REASONING_BUDGET_TOKENS,
    ReasoningConfig,
    reasoning_effort_as_reasoning,
    resolve_reasoning,
)
from framework.llm.response_formats import validate_response_format

LLM_CONFIG_KEYS: frozenset[str] = frozenset(
    {
        "model",
        "temperature",
        "max_tokens",
        "reasoning",
        "reasoning_effort",
        "include_reasoning",
        "top_p",
        "frequency_penalty",
        "presence_penalty",
        "response_format",
    }
)
# The ``llm_config`` keys a tenant owns on a system agent. Bootstrap converges
# every other key from code on each start, so only these are editable there.
TENANT_OWNED_SYSTEM_AGENT_LLM_CONFIG_KEYS: frozenset[str] = frozenset(
    {"reasoning", "reasoning_effort", "include_reasoning"}
)


def _validate_llm_config_values(
    config: Mapping[str, Any], field_name: str, *, check_response_format_model: bool = True
) -> None:
    if "model" in config:
        normalize_supported_model_id(
            config["model"],
            field_name=f"{field_name}.model",
            allow_none=False,
        )
        if get_model_category(config["model"]) != "chat":
            raise ValueError(
                f"{field_name}.model must be a chat model; configure the tenant image-generation model separately"
            )
    if "temperature" in config:
        temperature = config["temperature"]
        if isinstance(temperature, bool) or not isinstance(temperature, int | float):
            raise ValueError(f"{field_name}.temperature must be a number")
    if "max_tokens" in config:
        max_tokens = config["max_tokens"]
        if isinstance(max_tokens, bool) or not isinstance(max_tokens, int):
            raise ValueError(f"{field_name}.max_tokens must be an integer")
        if max_tokens < 1:
            raise ValueError(f"{field_name}.max_tokens must be a positive integer")
        model = config.get("model")
        model_spec = get_model_spec(model) if isinstance(model, str) else None
        if model_spec is not None and model_spec.max_tokens is not None and max_tokens > model_spec.max_tokens:
            raise ValueError(f"{field_name}.max_tokens cannot exceed {model_spec.max_tokens} for model '{model}'")
    if "reasoning_effort" in config:
        effort = config["reasoning_effort"]
        if not isinstance(effort, str) or effort not in REASONING_EFFORT_VALUES:
            supported = ", ".join(sorted(REASONING_EFFORT_VALUES))
            raise ValueError(f"{field_name}.reasoning_effort must be one of: {supported}")
    if "include_reasoning" in config and not isinstance(config["include_reasoning"], bool):
        raise ValueError(f"{field_name}.include_reasoning must be a boolean")
    if "reasoning" in config:
        reasoning = config["reasoning"]
        try:
            ReasoningConfig.model_validate(reasoning)
        except ValueError as exc:
            raise ValueError(f"{field_name}.reasoning is invalid") from exc
        if "reasoning_effort" in config:
            raise ValueError(f"{field_name}.reasoning and legacy reasoning_effort cannot both be supplied")
    _validate_optional_float_range(config, "top_p", field_name, minimum=0.0, maximum=1.0)
    _validate_optional_float_range(config, "frequency_penalty", field_name, minimum=-2.0, maximum=2.0)
    _validate_optional_float_range(config, "presence_penalty", field_name, minimum=-2.0, maximum=2.0)
    response_format = config.get("response_format")
    if response_format is not None:
        validate_response_format(response_format)
        model = config.get("model")
        if check_response_format_model and isinstance(model, str):
            validate_model_response_format(model, response_format)


def build_llm_config(
    config: object,
    *,
    field_name: str = "llm_config",
    defaults: Mapping[str, Any] | None = None,
    check_response_format_model: bool = True,
) -> dict[str, Any]:
    """Build a newly authored LLM config; a null value (including ``model``) leaves that setting unset."""
    if not isinstance(config, dict):
        raise ValueError(f"{field_name} must be an object")

    unknown_keys = sorted((set(defaults or {}) | set(config)) - LLM_CONFIG_KEYS)
    if unknown_keys:
        raise ValueError(f"{field_name} contains unsupported keys: {', '.join(unknown_keys)}")

    merged = {**dict(defaults or {}), **{key: value for key, value in config.items() if value is not None}}
    _validate_llm_config_values(merged, field_name, check_response_format_model=check_response_format_model)
    if merged.get("top_p") is not None and isinstance(merged.get("model"), str):
        validate_top_p_value(merged["model"], merged["top_p"], field_name=field_name)
    return merged


def validate_llm_config_update(
    update: dict[str, Any],
    *,
    field_name: str = "llm_config",
) -> dict[str, Any]:
    """Validate a partial update without rewriting its patch semantics; null clears a setting (``model`` included)."""
    unknown_keys = sorted(set(update) - LLM_CONFIG_KEYS)
    if unknown_keys:
        raise ValueError(f"{field_name} contains unsupported keys: {', '.join(unknown_keys)}")

    _validate_llm_config_values(
        {key: value for key, value in update.items() if value is not None},
        field_name,
    )
    if update.get("top_p") is not None and update.get("model") is not None:
        validate_top_p_value(update["model"], update["top_p"], field_name=field_name)
    return update


def apply_llm_config_update(
    current: Mapping[str, Any],
    update: Mapping[str, Any],
    *,
    defaults: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Apply a partial LLM-config update; null removes an optional setting.

    The result carries the reasoning choice as ``reasoning``, whichever key the patch or stored config used.
    """
    patch = validate_llm_config_update(dict(update))
    merged = dict(current)
    # A patch that chooses reasoning replaces the stored choice under either key.
    if patch.get("reasoning") is not None or patch.get("reasoning_effort") is not None:
        merged.pop("reasoning", None)
        merged.pop("reasoning_effort", None)
    for key, value in patch.items():
        if value is None:
            merged.pop(key, None)
        else:
            merged[key] = value
    return build_llm_config(reasoning_effort_as_reasoning(merged), defaults=defaults)


def _validate_optional_float_range(
    config: Mapping[str, Any],
    key: str,
    field_name: str,
    *,
    minimum: float,
    maximum: float,
) -> None:
    if key not in config:
        return
    value = config[key]
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise ValueError(f"{field_name}.{key} must be a number")
    if not minimum <= float(value) <= maximum:
        raise ValueError(f"{field_name}.{key} must be between {minimum:g} and {maximum:g}")


def validate_top_p_value(model: str, value: float, *, field_name: str = "llm_config") -> None:
    """Reject a Top P override the model does not support or a value outside its published range."""
    if not isinstance(model, str) or not supports_top_p(model):
        raise ValueError(f"{field_name}.model {model!r} does not support Top P overrides")
    _validate_optional_float_range({"top_p": value}, "top_p", field_name, minimum=0.0, maximum=1.0)
    spec = get_model_spec(model)
    if spec is None or not spec.accepts_top_p(float(value)):
        raise ValueError(f"{field_name}.top_p={value!r} is outside the supported range for model '{model}'")


class LLMGenerationConfig(BaseModel):
    """Validated generation knobs for framework-owned LLM operations."""

    model_config = ConfigDict(extra="forbid", strict=True)

    model: SupportedModelId | None = None
    temperature: float | None = None
    max_tokens: int | None = None
    reasoning: ReasoningConfig | None = None
    # Legacy input: validation converts it to ``reasoning``, so a validated config never carries it.
    reasoning_effort: ReasoningEffortValue | None = None
    # OpenRouter-only: controls OpenRouter's ``reasoning.exclude`` response-visibility
    # flag. Supplying it for any other provider's model is rejected at dispatch.
    include_reasoning: bool | None = None
    top_p: float | None = None
    frequency_penalty: float | None = None
    presence_penalty: float | None = None

    @model_validator(mode="before")
    @classmethod
    def validate_generation_config(cls, value: Any) -> Any:
        if isinstance(value, cls):
            return value
        if isinstance(value, dict) and "response_format" in value:
            raise ValueError("llm_config.response_format is owned by the operation and cannot be overridden")
        return reasoning_effort_as_reasoning(build_llm_config(value))

    @model_validator(mode="after")
    def validate_model_capabilities(self) -> Self:
        if self.model is None:
            return self

        spec = get_model_spec(self.model)
        if spec is None:
            raise ValueError(f"llm_config.model '{self.model}' has no ModelSpec")
        reasoning_config = self.reasoning or ReasoningConfig()
        resolve_reasoning(reasoning_config, spec)
        if self.max_tokens is not None and spec.max_tokens is not None and self.max_tokens > spec.max_tokens:
            raise ValueError(f"llm_config.max_tokens exceeds {spec.max_tokens} for model '{self.model}'")
        if self.temperature is not None and not spec.min_temperature <= self.temperature <= spec.max_temperature:
            raise ValueError(
                f"llm_config.temperature must be between {spec.min_temperature:g} and "
                f"{spec.max_temperature:g} for model '{self.model}'"
            )
        sampling_values = {
            "temperature": self.temperature,
            "top_p": self.top_p,
            "frequency_penalty": self.frequency_penalty,
            "presence_penalty": self.presence_penalty,
        }
        unsupported_sampling = [
            name
            for name, value in sampling_values.items()
            if value is not None and name not in spec.supported_sampling_params
        ]
        if unsupported_sampling:
            if "top_p" in unsupported_sampling:
                raise ValueError(f"llm_config.model '{self.model}' does not support Top P overrides")
            raise ValueError(
                f"llm_config.model '{self.model}' does not support sampling parameters: "
                f"{', '.join(unsupported_sampling)}"
            )
        if self.top_p is not None:
            validate_top_p_value(self.model, self.top_p)
        effective_effort = reasoning_config.effort
        thinking_enabled = effective_effort is not None and spec.thinking_mechanism is not None
        if thinking_enabled and spec.thinking_mechanism == "budget" and self.max_tokens is not None:
            assert effective_effort is not None
            budget_tokens = REASONING_BUDGET_TOKENS[effective_effort]
            if self.max_tokens <= budget_tokens:
                raise ValueError(
                    f"llm_config.max_tokens must exceed reasoning budget {budget_tokens} for model '{self.model}'"
                )
        return self
