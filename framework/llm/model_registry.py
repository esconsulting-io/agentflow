"""
Centralized registry of model specifications including context lengths and reasoning capabilities.
"""

from collections.abc import Iterable
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Annotated, Any, Literal, Mapping, Self, TypeAlias, get_args

from pydantic import AfterValidator, BaseModel, BeforeValidator, ConfigDict, Field, model_validator

from framework.llm.provider_ids import OPENROUTER_PROVIDER_ID
from framework.llm.response_formats import validate_response_format
from framework.llm.utils import extract_provider

SamplingParameter: TypeAlias = Literal["temperature", "top_p", "frequency_penalty", "presence_penalty"]
SAMPLING_PARAMETER_NAMES: tuple[SamplingParameter, ...] = (
    "temperature",
    "top_p",
    "frequency_penalty",
    "presence_penalty",
)
ALL_SAMPLING_PARAMS: frozenset[SamplingParameter] = frozenset(SAMPLING_PARAMETER_NAMES)
SAMPLING_PARAMS_WITHOUT_TOP_P: frozenset[SamplingParameter] = frozenset(
    {"temperature", "frequency_penalty", "presence_penalty"}
)
NO_SAMPLING_PARAMS: frozenset[SamplingParameter] = frozenset()

# A published rate table. ``None`` for a bucket means the provider or route
# publishes no rate for that operation — a fact, not a missing value, and the
# one signal billing needs to price the bucket at its conservative ceiling and
# flag the row as an estimate instead of inventing an exact price.
RateTable: TypeAlias = dict[str, Decimal | None]
ServiceTierRateTables: TypeAlias = dict[str, RateTable]


def exact_rate(value: Decimal | str | int | float) -> Decimal:
    """Return one finite, non-negative published rate without float arithmetic."""
    if isinstance(value, bool):
        raise ValueError("Published rates must be finite non-negative decimals")
    try:
        rate = value if isinstance(value, Decimal) else Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise ValueError("Published rates must be finite non-negative decimals") from exc
    if not rate.is_finite() or rate < 0:
        raise ValueError("Published rates must be finite non-negative decimals")
    return rate


def canonical_rate_string(value: Decimal | str | int | float) -> str:
    """Serialize a rate as a plain canonical decimal string (never exponent notation)."""
    rendered = format(exact_rate(value), "f")
    if "." in rendered:
        rendered = rendered.rstrip("0").rstrip(".")
    return rendered or "0"


def normalize_rate_table(value: Mapping[str, Decimal | str | int | float | None]) -> RateTable:
    """Normalize every published rate, keeping unpublished buckets as ``None``."""
    return {bucket: None if rate is None else exact_rate(rate) for bucket, rate in value.items()}


def serialize_rate_table(value: Mapping[str, Decimal | str | int | float | None]) -> dict[str, str | None]:
    """Serialize a rate table for the wire, preserving unpublished buckets as ``null``.

    Every bucket the table declares is emitted, including the unpublished ones.
    Dropping those keys would collapse "this route publishes no rate for that
    operation" into "the payload did not mention it", which a client cannot tell
    apart from an older response shape.
    """
    return {bucket: None if rate is None else canonical_rate_string(rate) for bucket, rate in value.items()}


def normalize_service_tier_rate_tables(
    value: Mapping[str, Mapping[str, Decimal | str | int | float | None]],
) -> ServiceTierRateTables:
    return {tier: normalize_rate_table(rates) for tier, rates in value.items()}


class ReasoningNotSupportedError(ValueError):
    """A reasoning control the effective model cannot honour.

    Every reasoning rejection — capability resolution and the dispatch-time
    clamp alike — raises this so the chat error classifier can present it as an
    actionable model-policy problem instead of an opaque ``internal_error``.
    The message is user-facing: name the model and the supported alternative.
    """


ReasoningEffortValue: TypeAlias = Literal["none", "minimal", "low", "medium", "high", "xhigh", "max"]
ReasoningMode: TypeAlias = Literal["omitted", "enabled", "disabled", "effort", "budget"]
ReasoningCapabilityState: TypeAlias = Literal["unsupported", "unknown", "supported", "mandatory"]
ReasoningEffortSupport: TypeAlias = Literal["unknown", "none", "allowlist", "all"]
ModelCategory: TypeAlias = Literal["chat", "embedding", "rerank"]
REASONING_EFFORT_VALUES: frozenset[str] = frozenset(get_args(ReasoningEffortValue))
DEFAULT_REASONING_EFFORT = "low"
_REASONING_EFFORT_ORDER: tuple[ReasoningEffortValue, ...] = get_args(ReasoningEffortValue)
_REASONING_EFFORT_RANK: dict[str, int] = {
    "none": 0,
    "minimal": 1,
    "low": 2,
    "medium": 3,
    "high": 4,
    "xhigh": 5,
    "max": 6,
}
_REASONING_BUDGET_TOKENS = {"minimal": 1024, "low": 1024, "medium": 2048, "high": 4096, "xhigh": 8192, "max": 16384}
GEMINI_REASONING_EFFORTS: list[str] = ["none", "low", "medium", "high"]


@dataclass(frozen=True)
class ReasoningCapabilities:
    """Presence-aware reasoning controls for one effective model route.

    ``default_effort`` is AgentFlow's explicit-enable default. It is separate
    from the provider behavior when the reasoning field is omitted, which is
    recorded by ``provider_default_effort`` when the provider publishes it.
    """

    state: ReasoningCapabilityState = "unknown"
    effort_support: ReasoningEffortSupport = "unknown"
    supported_efforts: tuple[ReasoningEffortValue, ...] = ()
    supports_max_tokens: bool | None = None
    default_effort: ReasoningEffortValue | None = None
    provider_default_effort: ReasoningEffortValue | None = None
    supports_enabled: bool = False
    supports_disabled: bool = False

    def __post_init__(self) -> None:
        if self.state not in {"unsupported", "unknown", "supported", "mandatory"}:
            raise ValueError(f"Invalid reasoning capability state: {self.state!r}")
        if self.effort_support not in {"unknown", "none", "allowlist", "all"}:
            raise ValueError(f"Invalid reasoning effort support: {self.effort_support!r}")
        if any(effort not in REASONING_EFFORT_VALUES for effort in self.supported_efforts):
            raise ValueError(f"Unsupported reasoning effort in capability metadata: {self.supported_efforts!r}")
        if len(set(self.supported_efforts)) != len(self.supported_efforts):
            raise ValueError("Reasoning effort capabilities must contain unique values")
        if self.effort_support == "allowlist" and not self.supported_efforts:
            raise ValueError("Reasoning effort allowlists must not be empty")
        if self.effort_support != "allowlist" and self.supported_efforts:
            raise ValueError("Reasoning efforts are only valid with allowlist support")
        if self.supports_max_tokens is not None and not isinstance(self.supports_max_tokens, bool):
            raise ValueError("supports_max_tokens must be a boolean or null")
        if not isinstance(self.supports_enabled, bool) or not isinstance(self.supports_disabled, bool):
            raise ValueError("supports_enabled and supports_disabled must be booleans")
        if self.default_effort is not None and self.default_effort not in REASONING_EFFORT_VALUES:
            raise ValueError(f"Invalid default reasoning effort: {self.default_effort!r}")
        if self.provider_default_effort is not None and self.provider_default_effort not in REASONING_EFFORT_VALUES:
            raise ValueError(f"Invalid provider default reasoning effort: {self.provider_default_effort!r}")
        if self.default_effort is not None and self.effort_support == "none":
            raise ValueError("A default reasoning effort requires effort support")
        if (
            self.default_effort is not None
            and self.effort_support == "allowlist"
            and self.default_effort not in self.supported_efforts
        ):
            raise ValueError("The default reasoning effort must be in the supported effort allowlist")
        if self.state == "mandatory" and self.supports_disabled:
            raise ValueError("Mandatory reasoning capabilities cannot support disabling")

    @classmethod
    def from_supported_efforts(
        cls,
        supported_efforts: list[str] | None,
    ) -> "ReasoningCapabilities":
        """Capabilities for a provider that publishes an exact effort allowlist.

        ``None`` means the provider publishes no reasoning controls at all,
        which is the ``unsupported`` state — not an unknown one.
        """
        if supported_efforts is None:
            return NO_REASONING_CONTROLS
        efforts = tuple(supported_efforts)
        if not efforts:
            raise ValueError("reasoning-capable models must declare at least one supported reasoning effort")
        if any(effort not in REASONING_EFFORT_VALUES for effort in efforts) or len(set(efforts)) != len(efforts):
            raise ValueError("reasoning.supported_efforts must contain unique known values")
        default_effort = (
            DEFAULT_REASONING_EFFORT
            if DEFAULT_REASONING_EFFORT in efforts
            else min(efforts, key=lambda candidate: _REASONING_EFFORT_RANK[candidate])
        )
        return cls(
            state="supported",
            effort_support="allowlist",
            supported_efforts=efforts,
            default_effort=default_effort,
            supports_enabled=True,
            supports_disabled="none" in efforts,
        )

    @classmethod
    def from_payload(cls, payload: Mapping[str, Any]) -> "ReasoningCapabilities":
        values = dict(payload)
        raw_efforts = values.get("supported_efforts", ())
        if not isinstance(raw_efforts, (list, tuple)):
            raise ValueError("reasoning.supported_efforts must be a list")
        values["supported_efforts"] = tuple(raw_efforts)
        return cls(**values)


# The positive statement that a model publishes no reasoning controls. Distinct
# from "unknown": a spec that omits ``reasoning`` is declaring this, not
# deferring the question.
NO_REASONING_CONTROLS = ReasoningCapabilities(state="unsupported")


@dataclass
class ModelSpec:
    """
    Model specification including context window, reasoning, and temperature capabilities.
    """

    name: str
    context_window: int | None
    provider: str
    description: str = ""
    # Cost per 1k tokens. Canonical source for both the /models UI endpoint
    # and billing (framework.billing.pricing.compute_cost). Keys:
    #   input          — non-cached input tokens
    #   output         — generated output tokens (reasoning billed as output)
    #   cached         — cached-read input tokens (discounted)
    #   cache_write    — published cache-creation input-token rate. ``None``
    #                    means the provider or route publishes no write rate;
    #                    billing prices such tokens at their conservative
    #                    ceiling and flags the row as an estimate.
    cost_per_1k_tokens: RateTable | None = None
    # Canonical reasoning capability contract — the single source every runtime
    # consumer reads. Every spec declares it explicitly; the default is the
    # positive statement "this model publishes no reasoning controls".
    reasoning: ReasoningCapabilities = field(default=NO_REASONING_CONTROLS, kw_only=True)
    # Optional alternate rate table for providers with prompt-length pricing tiers.
    # When present, billing switches to these rates if billable input tokens exceed
    # long_context_token_threshold.
    long_context_token_threshold: int | None = None
    long_context_cost_per_1k_tokens: RateTable | None = None
    # Optional provider service-tier rate tables keyed by tier name (for
    # example, "flex", "batch", "priority"). These are numeric pricing facts
    # supplied by the model catalog when upstream publishes them.
    service_tier_cost_per_1k_tokens: ServiceTierRateTables | None = None
    long_context_service_tier_cost_per_1k_tokens: ServiceTierRateTables | None = None
    # Optional max output token limit (UI hint; model/runtime may enforce differently)
    max_tokens: int | None = None
    # Temperature configuration (set min=max to enforce a fixed temperature)
    default_temperature: float = 0.0
    min_temperature: float = 0.0
    max_temperature: float = 2.0
    # Vision/image input support
    supports_vision: bool = False
    # Native function/tool calling support. ``None`` means the provider has
    # not published capability metadata; it is distinct from explicit false.
    supports_tools: bool | None = False
    supports_json_schema_response_format: bool = False
    # Provider-native text verbosity options, when the API exposes them.
    supported_text_verbosity: tuple[str, ...] | None = None
    # Bedrock-only gate: AWS enables prompt caching per model, so Bedrock
    # Claude specs must opt in before the chat path emits ``cache_control``
    # markers (LiteLLM's Converse route converts them to ``cachePoint``
    # blocks; unsupported models reject them). Direct Anthropic models all
    # honour ``cache_control``; this flag is not consulted for them.
    supports_prompt_caching: bool = False
    # Exact provider-published TTLs. Bedrock models must declare these per
    # model; an empty set means AgentFlow must not emit a TTL-specific marker.
    supported_prompt_cache_ttls: frozenset[str] = field(default_factory=frozenset)
    # How the provider realizes reasoning_effort as a thinking channel.
    # "budget": LiteLLM maps the effort to Anthropic extended-thinking
    # budget_tokens, so the chat path must fit the budget under max_tokens
    # and drop sampling overrides. "adaptive": LiteLLM maps the effort to
    # Anthropic adaptive thinking ({"type": "adaptive"} + output_config
    # effort, no budget_tokens), so the chat path drops sampling overrides
    # but never budget-clamps. None: reasoning_effort passes through
    # without request reshaping.
    thinking_mechanism: Literal["budget", "adaptive"] | None = None
    # Explicit provider support for each configurable sampling parameter. An
    # empty set is fail-closed: missing or malformed catalog metadata cannot
    # turn an unproven provider parameter into an allowed request.
    supported_sampling_params: frozenset[SamplingParameter] = field(default_factory=frozenset, kw_only=True)
    # Some providers support Top P only in a restricted interval. These fields
    # are reader-compatible metadata until the schema-8 writer is activated.
    top_p_min: float | None = field(default=None, kw_only=True)
    top_p_max: float | None = field(default=None, kw_only=True)
    top_p_max_inclusive: bool = field(default=True, kw_only=True)
    # ISO public release/snapshot date used for user-facing display order.
    released_at: str = field(kw_only=True)
    # Dynamic catalog metadata. Code-owned models keep this unset. Discovered
    # models set it so admin surfaces can keep them off by default while still
    # exposing current provider facts for explicit BYO opt-in.
    catalog_source: str | None = None
    catalog_discovered_at: str | None = None

    def __post_init__(self) -> None:
        if isinstance(self.reasoning, Mapping):
            self.reasoning = ReasoningCapabilities.from_payload(self.reasoning)
        elif not isinstance(self.reasoning, ReasoningCapabilities):
            raise ValueError("reasoning must be a ReasoningCapabilities object")
        # A native token budget is a property of the thinking mechanism: the
        # "budget" mechanism *is* Anthropic extended thinking's budget_tokens,
        # so those models accept an exact reasoning budget by construction.
        # Every such spec now declares it, so disagreement is a spec bug, not
        # something to silently rewrite.
        if (
            self.thinking_mechanism == "budget"
            and self.reasoning.state in {"supported", "mandatory"}
            and self.reasoning.supports_max_tokens is not True
        ):
            raise ValueError(
                f"'{self.name}' uses the budget thinking mechanism and must declare reasoning.supports_max_tokens=True"
            )
        if self.cost_per_1k_tokens is not None:
            self.cost_per_1k_tokens = normalize_rate_table(self.cost_per_1k_tokens)
        if self.long_context_cost_per_1k_tokens is not None:
            self.long_context_cost_per_1k_tokens = normalize_rate_table(self.long_context_cost_per_1k_tokens)
        if self.service_tier_cost_per_1k_tokens is not None:
            self.service_tier_cost_per_1k_tokens = normalize_service_tier_rate_tables(
                self.service_tier_cost_per_1k_tokens
            )
        if self.long_context_service_tier_cost_per_1k_tokens is not None:
            self.long_context_service_tier_cost_per_1k_tokens = normalize_service_tier_rate_tables(
                self.long_context_service_tier_cost_per_1k_tokens
            )
        supported = frozenset(self.supported_sampling_params)
        invalid = supported - set(SAMPLING_PARAMETER_NAMES)
        if invalid:
            raise ValueError(f"Unsupported sampling parameter names: {sorted(invalid)}")
        self.supported_sampling_params = supported
        for bound_name, bound in (("top_p_min", self.top_p_min), ("top_p_max", self.top_p_max)):
            if bound is not None and (isinstance(bound, bool) or not isinstance(bound, int | float)):
                raise ValueError(f"{bound_name} must be a number or null")
            if bound is not None and not 0 <= float(bound) <= 1:
                raise ValueError(f"{bound_name} must be between 0 and 1")
        if (
            self.top_p_min is not None
            and self.top_p_max is not None
            and (self.top_p_min > self.top_p_max or (self.top_p_min == self.top_p_max and not self.top_p_max_inclusive))
        ):
            raise ValueError("top_p_min/top_p_max must describe a non-empty interval")
        if not isinstance(self.top_p_max_inclusive, bool):
            raise ValueError("top_p_max_inclusive must be a boolean")
        cache_ttls = frozenset(self.supported_prompt_cache_ttls)
        if invalid_cache_ttls := cache_ttls - {"5m", "1h"}:
            raise ValueError(f"Unsupported prompt-cache TTLs: {sorted(invalid_cache_ttls)}")
        if cache_ttls and not self.supports_prompt_caching:
            raise ValueError("Prompt-cache TTLs require supports_prompt_caching=True")
        self.supported_prompt_cache_ttls = cache_ttls

    @property
    def supports_top_p(self) -> bool:
        """Whether this model explicitly supports a Top P override."""
        return "top_p" in self.supported_sampling_params

    def accepts_top_p(self, value: float) -> bool:
        """Whether ``value`` is inside this model's published Top P range."""
        if not self.supports_top_p:
            return False
        if self.top_p_min is not None and value < self.top_p_min:
            return False
        if self.top_p_max is not None:
            if self.top_p_max_inclusive and value > self.top_p_max:
                return False
            if not self.top_p_max_inclusive and value >= self.top_p_max:
                return False
        return True


TEXT_VERBOSITY_VALUES: tuple[str, ...] = ("low", "medium", "high")
MODEL_CAPABILITIES_CONTRACT_VERSION = 2


def _canonical_decimal(value: float | int) -> str:
    """Serialize public capability numbers without binary-float ambiguity."""
    normalized = Decimal(str(value)).normalize()
    rendered = format(normalized, "f")
    return "0" if rendered in {"-0", ""} else rendered


def sampling_constraints_payload(spec: ModelSpec) -> dict[str, dict[str, str | bool | None]]:
    """Return additive, extensible constraints for every supported control."""
    constraints: dict[str, dict[str, str | bool | None]] = {}
    for name in sorted(spec.supported_sampling_params):
        if name == "temperature":
            constraints[name] = {
                "minimum": _canonical_decimal(spec.min_temperature),
                "maximum": _canonical_decimal(spec.max_temperature),
                "minimum_inclusive": True,
                "maximum_inclusive": True,
                "default": _canonical_decimal(spec.default_temperature),
            }
        elif name == "top_p":
            minimum = spec.top_p_min if spec.top_p_min is not None else 0
            maximum = spec.top_p_max if spec.top_p_max is not None else 1
            safe_default = maximum if spec.top_p_max_inclusive else minimum
            constraints[name] = {
                "minimum": _canonical_decimal(minimum),
                "maximum": _canonical_decimal(maximum),
                "minimum_inclusive": True,
                "maximum_inclusive": spec.top_p_max_inclusive,
                "default": _canonical_decimal(safe_default),
            }
        elif name in {"frequency_penalty", "presence_penalty"}:
            constraints[name] = {
                "minimum": "-2",
                "maximum": "2",
                "minimum_inclusive": True,
                "maximum_inclusive": True,
                "default": "0",
            }
        else:
            # Future controls remain visible to newer clients without making
            # this producer invent bounds or causing older clients to fail.
            constraints[name] = {
                "minimum": None,
                "maximum": None,
                "minimum_inclusive": True,
                "maximum_inclusive": True,
                "default": None,
            }
    return constraints


def reasoning_capability_payload(capabilities: ReasoningCapabilities | None) -> dict[str, Any] | None:
    """Return the one JSON-safe capability projection used by API surfaces."""
    if capabilities is None:
        return None
    return {
        "state": capabilities.state,
        "effort_support": capabilities.effort_support,
        "supported_efforts": list(capabilities.supported_efforts),
        "supports_max_tokens": capabilities.supports_max_tokens,
        "default_effort": capabilities.default_effort,
        "provider_default_effort": capabilities.provider_default_effort,
        "supports_enabled": capabilities.supports_enabled,
        "supports_disabled": capabilities.supports_disabled,
    }


class ReasoningConfig(BaseModel):
    """One validated reasoning intent shared by API, agents, and transports."""

    model_config = ConfigDict(extra="forbid", strict=True)

    mode: ReasoningMode = "omitted"
    effort: ReasoningEffortValue | None = None
    reasoning_budget_tokens: int | None = Field(default=None, ge=1)

    @model_validator(mode="after")
    def validate_mode(self) -> Self:
        if self.mode in {"omitted", "enabled", "disabled"} and (
            self.effort is not None or self.reasoning_budget_tokens is not None
        ):
            raise ValueError(f"reasoning mode '{self.mode}' cannot include effort or reasoning budget")
        if self.mode == "effort":
            if self.effort is None or self.effort == "none":
                raise ValueError("reasoning effort mode requires an effort other than 'none'")
            if self.reasoning_budget_tokens is not None:
                raise ValueError("reasoning effort and reasoning budget are mutually exclusive")
        if self.mode == "budget" and self.reasoning_budget_tokens is None:
            raise ValueError("reasoning budget mode requires reasoning_budget_tokens")
        return self

    @classmethod
    def from_legacy(cls, reasoning_effort: str | None) -> "ReasoningConfig":
        if reasoning_effort is None:
            return cls()
        if reasoning_effort not in REASONING_EFFORT_VALUES:
            supported = ", ".join(sorted(REASONING_EFFORT_VALUES))
            raise ValueError(f"reasoning_effort must be one of: {supported}")
        if reasoning_effort == "none":
            return cls(mode="disabled")
        return cls(mode="effort", effort=reasoning_effort)


@dataclass(frozen=True)
class ReasoningDecision:
    """Runtime-only semantic result; provider IDs and wire evidence stay elsewhere."""

    config: ReasoningConfig
    reason: str
    effective_effort: str | None = None


def _reasoning_is_explicit(config: ReasoningConfig) -> bool:
    return config.mode != "omitted"


def resolve_reasoning(config: ReasoningConfig, spec: ModelSpec | None) -> ReasoningDecision:
    """Validate one intent against the effective model without rewriting it."""
    capabilities = getattr(spec, "reasoning", None) if spec is not None else None
    if spec is None or capabilities is None:
        if config.mode == "disabled":
            return ReasoningDecision(config=config, reason="disabled_unknown_model")
        if _reasoning_is_explicit(config):
            raise ReasoningNotSupportedError("Explicit reasoning controls require a known effective model capability")
        return ReasoningDecision(config=config, reason="omitted_unknown_model")

    if config.mode == "omitted":
        return ReasoningDecision(config=config, reason="omitted")
    if config.mode == "disabled":
        if capabilities.state == "mandatory":
            raise ReasoningNotSupportedError(f"Model '{spec.name}' requires reasoning and cannot be disabled")
        if capabilities.state in {"unsupported", "unknown"}:
            return ReasoningDecision(config=config, reason="disabled_unsupported")
        if not capabilities.supports_disabled:
            raise ReasoningNotSupportedError(f"Model '{spec.name}' requires reasoning and cannot be disabled")
        return ReasoningDecision(config=config, reason="disabled")
    if capabilities.state in {"unsupported", "unknown"}:
        raise ReasoningNotSupportedError(f"Model '{spec.name}' cannot prove support for explicit reasoning controls")
    if config.mode == "enabled":
        if not capabilities.supports_enabled:
            raise ReasoningNotSupportedError(f"Model '{spec.name}' does not expose an explicit enable control")
        if spec.provider != OPENROUTER_PROVIDER_ID and capabilities.default_effort is None:
            raise ReasoningNotSupportedError(
                f"Model '{spec.name}' does not expose a default effort for explicit enable"
            )
        return ReasoningDecision(
            config=config,
            reason="enabled",
            effective_effort=capabilities.default_effort,
        )
    if config.mode == "effort":
        assert config.effort is not None
        if capabilities.effort_support == "none":
            raise ReasoningNotSupportedError(f"Model '{spec.name}' does not expose an effort selector")
        if capabilities.effort_support == "unknown":
            raise ReasoningNotSupportedError(f"Model '{spec.name}' has unknown reasoning effort capabilities")
        if capabilities.effort_support == "allowlist" and config.effort not in capabilities.supported_efforts:
            raise ReasoningNotSupportedError(
                f"reasoning effort '{config.effort}' is not supported by model '{spec.name}'; "
                f"supported values: {list(capabilities.supported_efforts)}"
            )
        return ReasoningDecision(config=config, reason="effort", effective_effort=config.effort)
    if config.mode == "budget":
        if capabilities.supports_max_tokens is not True:
            raise ReasoningNotSupportedError(f"Model '{spec.name}' does not support an explicit reasoning token budget")
        return ReasoningDecision(config=config, reason="budget")
    raise ReasoningNotSupportedError(f"Unsupported reasoning mode {config.mode!r}")


def request_reasoning_efforts(capabilities: ReasoningCapabilities | None) -> list[ReasoningEffortValue] | None:
    """The exact effort values a request may carry for these capabilities.

    ``"none"`` is a capability fact (the model can be told not to think), never
    a request value: :class:`ReasoningConfig` rejects ``mode="effort"`` with
    ``effort="none"`` and expresses that intent as ``mode="disabled"``. Both the
    ``allowlist`` and ``all`` effort-support shapes go through here so the
    picker a client renders is exactly the set ``resolve_reasoning`` accepts.
    """
    if capabilities is None or capabilities.effort_support in {"none", "unknown"}:
        return None
    if capabilities.effort_support == "all":
        return [effort for effort in _REASONING_EFFORT_ORDER if effort != "none"]
    return [effort for effort in capabilities.supported_efforts if effort != "none"]


_REASONING_BUDGET_LABEL_PREFIX = "budget:"


def reasoning_config_label(config: ReasoningConfig) -> str:
    """One canonical short token for a reasoning intent.

    Surfaces that record a reasoning *transition* rather than dispatch one — the
    chat-configuration timeline in particular — need a single comparable,
    persistable string for each side. Every ``ReasoningConfig`` mode maps to
    exactly one token, so a budget change and an enable change are as
    representable as an effort change.
    """
    if config.mode == "effort":
        assert config.effort is not None
        return config.effort
    if config.mode == "budget":
        assert config.reasoning_budget_tokens is not None
        return f"{_REASONING_BUDGET_LABEL_PREFIX}{config.reasoning_budget_tokens}"
    if config.mode == "disabled":
        return "none"
    if config.mode == "enabled":
        return "enabled"
    return "default"


def supported_reasoning_efforts_payload(capabilities: ReasoningCapabilities | None) -> list[str] | None:
    """The effort picker one client should render for these capabilities.

    ``allowlist`` models publish exactly what they declared, including ``"none"``
    where they can be turned off — that is the shipped wire meaning of this
    field, and clients map ``"none"`` to ``mode="disabled"``.

    ``all`` models (OpenRouter routes whose upstream declares no restriction)
    used to publish ``null``, which rendered as an empty picker on exactly the
    models this control exists for. They now publish the full effort enum, with
    ``"none"`` included on the same condition an allowlist model would carry it:
    the model can actually stop reasoning.
    """
    if capabilities is None or capabilities.effort_support in {"none", "unknown"}:
        return None
    if capabilities.effort_support == "allowlist":
        return list(capabilities.supported_efforts)
    return [effort for effort in _REASONING_EFFORT_ORDER if effort != "none" or capabilities.supports_disabled]


BACKGROUND_REASONING_EFFORT: ReasoningEffortValue = "low"


def background_reasoning_for_model(model: str) -> ReasoningConfig:
    """The pinned reasoning intent for framework-owned background helper calls.

    Summaries, titles, guardrails, KB enrichment, query rewriting, vision
    captions and the rest are background work: they want the cheapest thinking
    that still answers, and they must never inherit whatever the chat path
    happens to default to — a default change would silently move their cost and
    latency budget.

    This reproduces exactly the contract the deleted global
    ``DEFAULT_CHAT_REASONING_EFFORT = "low"`` carried through the equally
    deleted ``map_reasoning_effort_for_model``: ``"low"``, raised to the
    model's floor when its lowest selectable effort is above low, and omitted
    entirely for models with no reasoning controls. Pinning a bare ``effort="low"`` instead
    would turn every non-reasoning helper model into a hard rejection — 33 of
    the 71 code-owned specs declare no reasoning controls at all.

    The pin is computed against the model the caller names. If tenant model
    policy later remaps the request to a model that cannot honour it, the
    dispatch boundary rejects it loudly rather than quietly changing the intent.
    """
    efforts = request_reasoning_efforts(getattr(get_model_spec(model), "reasoning", None))
    if not efforts:
        return ReasoningConfig()
    if BACKGROUND_REASONING_EFFORT in efforts:
        return ReasoningConfig(mode="effort", effort=BACKGROUND_REASONING_EFFORT)
    floor = min(efforts, key=lambda effort: _REASONING_EFFORT_RANK[effort])
    if _REASONING_EFFORT_RANK[BACKGROUND_REASONING_EFFORT] < _REASONING_EFFORT_RANK[floor]:
        return ReasoningConfig(mode="effort", effort=floor)
    raise ReasoningNotSupportedError(
        f"Model '{model}' does not support background reasoning effort "
        f"'{BACKGROUND_REASONING_EFFORT}'; supported values: {efforts}"
    )


def cheapest_supported_reasoning(spec: ModelSpec | None) -> ReasoningConfig:
    """The cheapest reasoning intent ``spec`` actually accepts.

    Callers that only want to warm a connection or a prompt cache want the
    least thinking the model will agree to. ``mode="disabled"`` is cheapest but
    is a hard error on models that cannot stop reasoning, so fall back to the
    lowest supported effort, then to ``mode="omitted"`` (send no reasoning
    control at all) for models that expose no selector.
    """
    capabilities = getattr(spec, "reasoning", None) if spec is not None else None
    if capabilities is None or capabilities.state in {"unsupported", "unknown"}:
        return ReasoningConfig(mode="disabled")
    if capabilities.supports_disabled:
        return ReasoningConfig(mode="disabled")
    efforts = request_reasoning_efforts(capabilities)
    if efforts:
        return ReasoningConfig(mode="effort", effort=min(efforts, key=lambda e: _REASONING_EFFORT_RANK[e]))
    return ReasoningConfig(mode="omitted")


def encode_openrouter_reasoning(decision: ReasoningDecision, spec: ModelSpec) -> dict[str, Any]:
    """Encode an already-validated decision for OpenRouter Chat Completions."""
    if spec.provider != "openrouter":
        raise ValueError(f"OpenRouter reasoning encoding received non-OpenRouter model '{spec.name}'")
    if decision.config.mode == "omitted":
        return {}
    if decision.config.mode == "enabled":
        return {"enabled": True}
    if decision.config.mode == "disabled":
        return {"enabled": False} if spec.reasoning and spec.reasoning.state in {"supported", "mandatory"} else {}
    if decision.config.mode == "effort":
        assert decision.config.effort is not None
        return {"effort": decision.config.effort}
    if decision.config.mode == "budget":
        assert decision.config.reasoning_budget_tokens is not None
        return {"max_tokens": decision.config.reasoning_budget_tokens}
    raise ValueError(f"Unsupported OpenRouter reasoning mode: {decision.config.mode!r}")


def encode_openrouter_reasoning_visibility(
    include_reasoning: bool | None,
    spec: ModelSpec,
) -> dict[str, Any]:
    """Encode response visibility without changing the reasoning decision.

    OpenRouter's ``exclude`` flag controls whether reasoning is returned to the
    caller; it does not enable, disable, or select the model's reasoning mode.
    Keep this carrier separate from :class:`ReasoningConfig` so the runtime
    cannot accidentally treat a display preference as a reasoning request.
    """
    if include_reasoning is None:
        return {}
    if spec.provider != OPENROUTER_PROVIDER_ID:
        raise ValueError(f"OpenRouter reasoning visibility received non-OpenRouter model '{spec.name}'")
    return {"exclude": not include_reasoning}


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

# Immutable initial tenant selection. New catalog entries must be explicitly
# enabled by an admin, including entries later added to the code-owned registry.
DEFAULT_ENABLED_MODEL_IDS: tuple[str, ...] = (
    "openai/gpt-5.5",
    "openai/gpt-5.5-pro",
    "openai/gpt-5.4",
    "openai/gpt-5.4-mini",
    "openai/gpt-5.4-nano",
    "anthropic/claude-sonnet-4-20250514",
    "anthropic/claude-opus-4-20250522",
    "anthropic/claude-opus-4-1-20250805",
    "anthropic/claude-opus-4-5-20251101",
    "anthropic/claude-opus-4-6",
    "anthropic/claude-sonnet-4-6",
    "anthropic/claude-opus-4-7",
    "anthropic/claude-opus-4-8",
    "anthropic/claude-sonnet-4-5-20250929",
    "anthropic/claude-haiku-4-5-20251001",
    "bedrock/anthropic.claude-sonnet-4-20250514-v1:0",
    "bedrock/anthropic.claude-3-7-sonnet-20250219-v1:0",
    "bedrock/anthropic.claude-3-5-sonnet-20241022-v2:0",
    "bedrock/anthropic.claude-3-5-haiku-20241022-v1:0",
    "xai/grok-3",
    "xai/grok-3-mini",
    "xai/grok-4",
    "xai/grok-4.3",
    "xai/grok-4.20",
    "xai/grok-4.20-0309-reasoning",
    "xai/grok-4.20-non-reasoning",
    "xai/grok-4.20-0309-non-reasoning",
    "xai/grok-4.20-multi-agent",
    "xai/grok-4.20-multi-agent-0309",
    "xai/grok-4-1-fast-reasoning",
    "xai/grok-4-1-fast-non-reasoning",
    "gemini/gemini-3.1-pro-preview",
    "gemini/gemini-3-flash-preview",
    "gemini/gemini-3.5-flash",
    "gemini/gemini-3.1-flash-lite",
    "gemini/gemini-2.5-pro",
    "gemini/gemini-2.5-flash",
    "gemini/gemini-2.5-flash-lite",
    "openrouter/cohere/north-mini-code:free",
    "openrouter/deepseek/deepseek-v4-flash",
    "openrouter/deepseek/deepseek-v4-pro",
    "openrouter/google/gemma-3-27b-it",
    "openrouter/meta-llama/llama-3.3-70b-instruct",
    "openrouter/meta/muse-spark-1.1",
    "openrouter/minimax/minimax-m3",
    "openrouter/mistralai/codestral-2508",
    "openrouter/mistralai/mistral-large-2512",
    "openrouter/moonshotai/kimi-k3",
    "openrouter/nvidia/nemotron-3-nano-30b-a3b:free",
    "openrouter/openai/gpt-oss-safeguard-20b",
    "openrouter/poolside/laguna-s-2.1",
    "openrouter/qwen/qwen3-235b-a22b-thinking-2507",
    "openrouter/qwen/qwen3.7-max",
    "openrouter/thinkingmachines/inkling",
    "openrouter/z-ai/glm-5.2",
)

DEEPSEEK_V4_REASONING_MODELS: frozenset[str] = frozenset(
    {
        "openrouter/deepseek/deepseek-v4-pro",
        "openrouter/deepseek/deepseek-v4-flash",
    }
)


# LiteLLM route prefixes that map to a different application provider key.
_PROVIDER_ALIASES = {"gemini": "google"}


# Canonical model registry — one entry per model, keyed by provider-prefixed ID.
# Bare-name aliases (e.g. "gpt-5") are derived automatically below.
_CANONICAL_REGISTRY: dict[str, ModelSpec] = {
    # === OpenAI GPT-5.6 Series ===
    "openai/gpt-5.6-sol": ModelSpec(
        "GPT-5.6 Sol",
        1050000,
        "openai",
        "OpenAI's frontier GPT-5.6 model for complex professional work",
        reasoning=ReasoningCapabilities(
            state="supported",
            effort_support="allowlist",
            supported_efforts=("none", "low", "medium", "high", "xhigh", "max"),
            default_effort="low",
            supports_enabled=True,
            supports_disabled=True,
        ),
        cost_per_1k_tokens={
            "input": Decimal("0.004"),
            "output": Decimal("0.02"),
            "cached": Decimal("0.0004"),
            "cache_write": None,
        },
        long_context_token_threshold=272000,
        long_context_cost_per_1k_tokens={
            "input": Decimal("0.008"),
            "output": Decimal("0.03"),
            "cached": Decimal("0.0008"),
            "cache_write": None,
        },
        max_tokens=128000,
        default_temperature=1.0,
        min_temperature=1.0,
        max_temperature=1.0,
        supports_vision=True,
        supports_tools=True,
        supports_json_schema_response_format=True,
        supported_text_verbosity=TEXT_VERBOSITY_VALUES,
        supported_sampling_params=SAMPLING_PARAMS_WITHOUT_TOP_P,
        released_at="2026-07-09",
    ),
    "openai/gpt-5.6-terra": ModelSpec(
        "GPT-5.6 Terra",
        1050000,
        "openai",
        "Balanced GPT-5.6 model for everyday production workloads",
        reasoning=ReasoningCapabilities(
            state="supported",
            effort_support="allowlist",
            supported_efforts=("none", "low", "medium", "high", "xhigh", "max"),
            default_effort="low",
            supports_enabled=True,
            supports_disabled=True,
        ),
        cost_per_1k_tokens={
            "input": Decimal("0.002"),
            "output": Decimal("0.012"),
            "cached": Decimal("0.0002"),
            "cache_write": None,
        },
        long_context_token_threshold=272000,
        long_context_cost_per_1k_tokens={
            "input": Decimal("0.004"),
            "output": Decimal("0.018"),
            "cached": Decimal("0.0004"),
            "cache_write": None,
        },
        max_tokens=128000,
        default_temperature=1.0,
        min_temperature=1.0,
        max_temperature=1.0,
        supports_vision=True,
        supports_tools=True,
        supports_json_schema_response_format=True,
        supported_text_verbosity=TEXT_VERBOSITY_VALUES,
        supported_sampling_params=SAMPLING_PARAMS_WITHOUT_TOP_P,
        released_at="2026-07-09",
    ),
    "openai/gpt-5.6-luna": ModelSpec(
        "GPT-5.6 Luna",
        1050000,
        "openai",
        "Cost-efficient GPT-5.6 model for high-volume workloads",
        reasoning=ReasoningCapabilities(
            state="supported",
            effort_support="allowlist",
            supported_efforts=("none", "low", "medium", "high", "xhigh", "max"),
            default_effort="low",
            supports_enabled=True,
            supports_disabled=True,
        ),
        cost_per_1k_tokens={
            "input": Decimal("0.0002"),
            "output": Decimal("0.0012"),
            "cached": Decimal("0.00002"),
            "cache_write": None,
        },
        long_context_token_threshold=272000,
        long_context_cost_per_1k_tokens={
            "input": Decimal("0.0004"),
            "output": Decimal("0.0018"),
            "cached": Decimal("0.00004"),
            "cache_write": None,
        },
        max_tokens=128000,
        default_temperature=1.0,
        min_temperature=1.0,
        max_temperature=1.0,
        supports_vision=True,
        supports_tools=True,
        supports_json_schema_response_format=True,
        supported_text_verbosity=TEXT_VERBOSITY_VALUES,
        supported_sampling_params=SAMPLING_PARAMS_WITHOUT_TOP_P,
        released_at="2026-07-09",
    ),
    # === OpenAI GPT-5.5 / GPT-5.4 Series ===
    "openai/gpt-5.5": ModelSpec(
        "GPT-5.5 Thinking",
        1050000,
        "openai",
        "OpenAI's best model for agents, coding, and long-context professional work",
        reasoning=ReasoningCapabilities(
            state="supported",
            effort_support="allowlist",
            supported_efforts=("none", "low", "medium", "high", "xhigh"),
            default_effort="low",
            supports_enabled=True,
            supports_disabled=True,
        ),
        cost_per_1k_tokens={
            "input": Decimal("0.005"),
            "output": Decimal("0.03"),
            "cached": Decimal("0.0005"),
            "cache_write": None,
        },
        long_context_token_threshold=272000,
        long_context_cost_per_1k_tokens={
            "input": Decimal("0.01"),
            "output": Decimal("0.045"),
            "cached": Decimal("0.001"),
            "cache_write": None,
        },
        max_tokens=128000,
        default_temperature=1.0,
        min_temperature=1.0,
        max_temperature=1.0,
        supports_vision=True,
        supports_tools=True,
        supports_json_schema_response_format=True,
        supported_text_verbosity=TEXT_VERBOSITY_VALUES,
        supported_sampling_params=SAMPLING_PARAMS_WITHOUT_TOP_P,
        released_at="2026-04-23",
    ),
    "openai/gpt-5.5-pro": ModelSpec(
        "GPT-5.5 Pro",
        1050000,
        "openai",
        "Higher-accuracy GPT-5.5 variant for the hardest professional and research workflows",
        reasoning=ReasoningCapabilities(
            state="supported",
            effort_support="allowlist",
            supported_efforts=("medium", "high", "xhigh"),
            default_effort="medium",
            supports_enabled=True,
        ),
        cost_per_1k_tokens={"input": Decimal("0.03"), "output": Decimal("0.18"), "cached": None, "cache_write": None},
        long_context_token_threshold=272000,
        long_context_cost_per_1k_tokens={
            "input": Decimal("0.06"),
            "output": Decimal("0.27"),
            "cached": None,
            "cache_write": None,
        },
        max_tokens=128000,
        default_temperature=1.0,
        min_temperature=1.0,
        max_temperature=1.0,
        supports_vision=True,
        supports_tools=True,
        supports_json_schema_response_format=True,
        supported_text_verbosity=TEXT_VERBOSITY_VALUES,
        supported_sampling_params=SAMPLING_PARAMS_WITHOUT_TOP_P,
        released_at="2026-04-23",
    ),
    "openai/gpt-5.4": ModelSpec(
        "GPT-5.4",
        1050000,
        "openai",
        "Frontier model for agentic, coding, and professional workflows",
        reasoning=ReasoningCapabilities(
            state="supported",
            effort_support="allowlist",
            supported_efforts=("none", "low", "medium", "high", "xhigh"),
            default_effort="low",
            supports_enabled=True,
            supports_disabled=True,
        ),
        cost_per_1k_tokens={
            "input": Decimal("0.0025"),
            "output": Decimal("0.015"),
            "cached": Decimal("0.00025"),
            "cache_write": None,
        },
        long_context_token_threshold=272000,
        long_context_cost_per_1k_tokens={
            "input": Decimal("0.005"),
            "output": Decimal("0.0225"),
            "cached": Decimal("0.0005"),
            "cache_write": None,
        },
        max_tokens=128000,
        default_temperature=1.0,
        min_temperature=1.0,
        max_temperature=1.0,
        supports_vision=True,
        supports_tools=True,
        supports_json_schema_response_format=True,
        supported_text_verbosity=TEXT_VERBOSITY_VALUES,
        supported_sampling_params=SAMPLING_PARAMS_WITHOUT_TOP_P,
        released_at="2026-03-05",
    ),
    "openai/gpt-5.4-mini": ModelSpec(
        "GPT-5.4 mini",
        272000,
        "openai",
        "Strongest mini model for coding, computer use, and subagents",
        reasoning=ReasoningCapabilities(
            state="supported",
            effort_support="allowlist",
            supported_efforts=("none", "low", "medium", "high", "xhigh"),
            default_effort="low",
            supports_enabled=True,
            supports_disabled=True,
        ),
        cost_per_1k_tokens={
            "input": Decimal("0.00075"),
            "output": Decimal("0.0045"),
            "cached": Decimal("0.000075"),
            "cache_write": None,
        },
        max_tokens=128000,
        default_temperature=1.0,
        min_temperature=1.0,
        max_temperature=1.0,
        supports_vision=True,
        supports_tools=True,
        supports_json_schema_response_format=True,
        supported_text_verbosity=TEXT_VERBOSITY_VALUES,
        supported_sampling_params=SAMPLING_PARAMS_WITHOUT_TOP_P,
        released_at="2026-03-17",
    ),
    "openai/gpt-5.4-nano": ModelSpec(
        "GPT-5.4 nano",
        272000,
        "openai",
        "Cheapest GPT-5.4-class model for high-volume tasks",
        reasoning=ReasoningCapabilities(
            state="supported",
            effort_support="allowlist",
            supported_efforts=("none", "low", "medium", "high", "xhigh"),
            default_effort="low",
            supports_enabled=True,
            supports_disabled=True,
        ),
        cost_per_1k_tokens={
            "input": Decimal("0.0002"),
            "output": Decimal("0.00125"),
            "cached": Decimal("0.00002"),
            "cache_write": None,
        },
        max_tokens=128000,
        default_temperature=1.0,
        min_temperature=1.0,
        max_temperature=1.0,
        supports_vision=True,
        supports_tools=True,
        supports_json_schema_response_format=True,
        supported_text_verbosity=TEXT_VERBOSITY_VALUES,
        supported_sampling_params=ALL_SAMPLING_PARAMS,
        released_at="2026-03-17",
    ),
    # === Anthropic Claude 4+ ===
    # Extended-thinking Claude models declare reasoning efforts so the chat
    # path enables Anthropic's native thinking channel, via one of two
    # mechanisms. thinking_mechanism="budget" (Claude 4.0–4.5): LiteLLM maps
    # each effort to a thinking budget_tokens value (low=1024, medium=2048,
    # high=4096, xhigh=8192, max=16384), and Anthropic requires
    # budget_tokens < max_tokens — each spec declares exactly the efforts
    # whose budgets fit under its max_tokens, which is LiteLLM's
    # max_output_tokens for the model. thinking_mechanism="adaptive"
    # (Claude 4.6+): LiteLLM maps every effort to thinking
    # {"type": "adaptive"} plus output_config {"effort": ...} with no
    # budget_tokens, so no budget fitting applies — each spec declares
    # exactly the efforts LiteLLM's request-build gate accepts for the model
    # ("xhigh" is Opus 4.7+ only). "none" disables thinking on both
    # mechanisms.
    "anthropic/claude-sonnet-4-20250514": ModelSpec(
        "Claude Sonnet 4",
        200000,
        "anthropic",
        "Claude 4 Sonnet model",
        reasoning=ReasoningCapabilities(
            state="supported",
            effort_support="allowlist",
            supported_efforts=("none", "low", "medium", "high", "xhigh", "max"),
            supports_max_tokens=True,
            default_effort="low",
            supports_enabled=True,
            supports_disabled=True,
        ),
        cost_per_1k_tokens={
            "input": Decimal("0.003"),
            "output": Decimal("0.015"),
            "cached": Decimal("0.0003"),
            "cache_write": Decimal("0.00375"),
        },
        max_tokens=64000,
        default_temperature=0.7,
        max_temperature=1.0,
        supports_vision=True,
        thinking_mechanism="budget",
        supports_tools=True,
        supports_json_schema_response_format=True,
        supported_sampling_params=ALL_SAMPLING_PARAMS,
        released_at="2025-05-22",
    ),
    "anthropic/claude-opus-4-20250522": ModelSpec(
        "Claude Opus 4",
        200000,
        "anthropic",
        "Claude 4 flagship model",
        reasoning=ReasoningCapabilities(
            state="supported",
            effort_support="allowlist",
            supported_efforts=("none", "low", "medium", "high", "xhigh", "max"),
            supports_max_tokens=True,
            default_effort="low",
            supports_enabled=True,
            supports_disabled=True,
        ),
        cost_per_1k_tokens={
            "input": Decimal("0.015"),
            "output": Decimal("0.075"),
            "cached": Decimal("0.0015"),
            "cache_write": Decimal("0.01875"),
        },
        max_tokens=32000,
        default_temperature=0.7,
        max_temperature=1.0,
        supports_vision=True,
        thinking_mechanism="budget",
        supports_tools=True,
        supports_json_schema_response_format=True,
        supported_sampling_params=ALL_SAMPLING_PARAMS,
        released_at="2025-05-22",
    ),
    "anthropic/claude-opus-4-1-20250805": ModelSpec(
        "Claude Opus 4.1",
        200000,
        "anthropic",
        "Claude 4.1 enhanced model",
        reasoning=ReasoningCapabilities(
            state="supported",
            effort_support="allowlist",
            supported_efforts=("none", "low", "medium", "high", "xhigh", "max"),
            supports_max_tokens=True,
            default_effort="low",
            supports_enabled=True,
            supports_disabled=True,
        ),
        cost_per_1k_tokens={
            "input": Decimal("0.015"),
            "output": Decimal("0.075"),
            "cached": Decimal("0.0015"),
            "cache_write": Decimal("0.01875"),
        },
        max_tokens=32000,
        default_temperature=0.7,
        max_temperature=1.0,
        supports_vision=True,
        thinking_mechanism="budget",
        supports_tools=True,
        supports_json_schema_response_format=True,
        supported_sampling_params=ALL_SAMPLING_PARAMS,
        released_at="2025-08-05",
    ),
    "anthropic/claude-opus-4-5-20251101": ModelSpec(
        "Claude Opus 4.5",
        200000,
        "anthropic",
        "Claude 4.5 flagship model",
        reasoning=ReasoningCapabilities(
            state="supported",
            effort_support="allowlist",
            supported_efforts=("none", "low", "medium", "high", "xhigh", "max"),
            supports_max_tokens=True,
            default_effort="low",
            supports_enabled=True,
            supports_disabled=True,
        ),
        cost_per_1k_tokens={
            "input": Decimal("0.005"),
            "output": Decimal("0.025"),
            "cached": Decimal("0.0005"),
            "cache_write": Decimal("0.00625"),
        },
        max_tokens=64000,
        default_temperature=0.7,
        max_temperature=1.0,
        supports_vision=True,
        thinking_mechanism="budget",
        supports_tools=True,
        supports_json_schema_response_format=True,
        supported_sampling_params=ALL_SAMPLING_PARAMS,
        released_at="2025-11-24",
    ),
    "anthropic/claude-opus-4-6": ModelSpec(
        "Claude Opus 4.6",
        1000000,
        "anthropic",
        "Anthropic's most intelligent model for agents and coding",
        reasoning=ReasoningCapabilities(
            state="supported",
            effort_support="allowlist",
            supported_efforts=("none", "low", "medium", "high", "max"),
            default_effort="low",
            supports_enabled=True,
            supports_disabled=True,
        ),
        cost_per_1k_tokens={
            "input": Decimal("0.005"),
            "output": Decimal("0.025"),
            "cached": Decimal("0.0005"),
            "cache_write": Decimal("0.00625"),
        },
        max_tokens=128000,
        default_temperature=0.7,
        max_temperature=1.0,
        supports_vision=True,
        thinking_mechanism="adaptive",
        supports_tools=True,
        supports_json_schema_response_format=True,
        supported_sampling_params=ALL_SAMPLING_PARAMS,
        released_at="2026-02-05",
    ),
    "anthropic/claude-sonnet-4-6": ModelSpec(
        "Claude Sonnet 4.6",
        1000000,
        "anthropic",
        "Anthropic's latest Sonnet model for agents, coding, and long-context reasoning",
        reasoning=ReasoningCapabilities(
            state="supported",
            effort_support="allowlist",
            supported_efforts=("none", "low", "medium", "high", "max"),
            default_effort="low",
            supports_enabled=True,
            supports_disabled=True,
        ),
        cost_per_1k_tokens={
            "input": Decimal("0.003"),
            "output": Decimal("0.015"),
            "cached": Decimal("0.0003"),
            "cache_write": Decimal("0.00375"),
        },
        max_tokens=64000,
        default_temperature=0.7,
        max_temperature=1.0,
        supports_vision=True,
        thinking_mechanism="adaptive",
        supports_tools=True,
        supports_json_schema_response_format=True,
        supported_sampling_params=ALL_SAMPLING_PARAMS,
        released_at="2026-02-17",
    ),
    "anthropic/claude-opus-4-7": ModelSpec(
        "Claude Opus 4.7",
        1000000,
        "anthropic",
        "Claude Opus model for complex reasoning, vision tasks, memory, and agentic coding",
        reasoning=ReasoningCapabilities(
            state="supported",
            effort_support="allowlist",
            supported_efforts=("none", "low", "medium", "high", "xhigh", "max"),
            default_effort="low",
            supports_enabled=True,
            supports_disabled=True,
        ),
        cost_per_1k_tokens={
            "input": Decimal("0.005"),
            "output": Decimal("0.025"),
            "cached": Decimal("0.0005"),
            "cache_write": Decimal("0.00625"),
        },
        max_tokens=128000,
        default_temperature=0.7,
        max_temperature=1.0,
        supports_vision=True,
        thinking_mechanism="adaptive",
        supports_tools=True,
        supports_json_schema_response_format=True,
        supported_sampling_params=NO_SAMPLING_PARAMS,
        released_at="2026-04-16",
    ),
    "anthropic/claude-opus-4-8": ModelSpec(
        "Claude Opus 4.8",
        1000000,
        "anthropic",
        "Anthropic's newest Opus model for long-running agents, coding, and professional workflows",
        reasoning=ReasoningCapabilities(
            state="supported",
            effort_support="allowlist",
            supported_efforts=("none", "low", "medium", "high", "xhigh", "max"),
            default_effort="low",
            supports_enabled=True,
            supports_disabled=True,
        ),
        cost_per_1k_tokens={
            "input": Decimal("0.005"),
            "output": Decimal("0.025"),
            "cached": Decimal("0.0005"),
            "cache_write": Decimal("0.00625"),
        },
        max_tokens=128000,
        default_temperature=0.7,
        max_temperature=1.0,
        supports_vision=True,
        thinking_mechanism="adaptive",
        supports_tools=True,
        supports_json_schema_response_format=True,
        supported_sampling_params=NO_SAMPLING_PARAMS,
        released_at="2026-05-28",
    ),
    "anthropic/claude-sonnet-4-5-20250929": ModelSpec(
        "Claude Sonnet 4.5",
        200000,
        "anthropic",
        "Claude 4.5 balanced model",
        reasoning=ReasoningCapabilities(
            state="supported",
            effort_support="allowlist",
            supported_efforts=("none", "low", "medium", "high", "xhigh", "max"),
            supports_max_tokens=True,
            default_effort="low",
            supports_enabled=True,
            supports_disabled=True,
        ),
        cost_per_1k_tokens={
            "input": Decimal("0.003"),
            "output": Decimal("0.015"),
            "cached": Decimal("0.0003"),
            "cache_write": Decimal("0.00375"),
        },
        max_tokens=64000,
        default_temperature=0.7,
        max_temperature=1.0,
        supports_vision=True,
        thinking_mechanism="budget",
        supports_tools=True,
        supports_json_schema_response_format=True,
        supported_sampling_params=ALL_SAMPLING_PARAMS,
        released_at="2025-09-29",
    ),
    "anthropic/claude-haiku-4-5-20251001": ModelSpec(
        "Claude Haiku 4.5",
        200000,
        "anthropic",
        "Claude 4.5 fast and efficient model",
        reasoning=ReasoningCapabilities(
            state="supported",
            effort_support="allowlist",
            supported_efforts=("none", "low", "medium", "high", "xhigh", "max"),
            supports_max_tokens=True,
            default_effort="low",
            supports_enabled=True,
            supports_disabled=True,
        ),
        cost_per_1k_tokens={
            "input": Decimal("0.001"),
            "output": Decimal("0.005"),
            "cached": Decimal("0.0001"),
            "cache_write": Decimal("0.00125"),
        },
        max_tokens=64000,
        default_temperature=0.7,
        max_temperature=1.0,
        supports_vision=True,
        thinking_mechanism="budget",
        supports_tools=True,
        supports_json_schema_response_format=True,
        supported_sampling_params=ALL_SAMPLING_PARAMS,
        released_at="2025-10-15",
    ),
    "anthropic/claude-sonnet-5": ModelSpec(
        "Claude Sonnet 5",
        1000000,
        "anthropic",
        "Anthropic's latest Sonnet model for fast, capable agentic work",
        reasoning=ReasoningCapabilities(
            state="supported",
            effort_support="allowlist",
            supported_efforts=("low", "medium", "high", "max"),
            default_effort="low",
            supports_enabled=True,
        ),
        cost_per_1k_tokens={
            "input": Decimal("0.002"),
            "output": Decimal("0.01"),
            "cached": Decimal("0.0002"),
            "cache_write": Decimal("0.0025"),
        },
        max_tokens=128000,
        default_temperature=1.0,
        min_temperature=1.0,
        max_temperature=1.0,
        supports_vision=True,
        thinking_mechanism="adaptive",
        supports_tools=True,
        supports_json_schema_response_format=True,
        supported_sampling_params=NO_SAMPLING_PARAMS,
        released_at="2026-06-30",
    ),
    "anthropic/claude-opus-5": ModelSpec(
        "Claude Opus 5",
        1000000,
        "anthropic",
        "Anthropic's flagship model for complex agentic and enterprise work",
        reasoning=ReasoningCapabilities(
            state="supported",
            effort_support="allowlist",
            supported_efforts=("low", "medium", "high", "xhigh", "max"),
            default_effort="low",
            supports_enabled=True,
        ),
        cost_per_1k_tokens={
            "input": Decimal("0.005"),
            "output": Decimal("0.025"),
            "cached": Decimal("0.0005"),
            "cache_write": Decimal("0.00625"),
        },
        max_tokens=128000,
        default_temperature=1.0,
        min_temperature=1.0,
        max_temperature=1.0,
        supports_vision=True,
        thinking_mechanism="adaptive",
        supports_tools=True,
        supports_json_schema_response_format=True,
        supported_sampling_params=NO_SAMPLING_PARAMS,
        released_at="2026-07-24",
    ),
    "anthropic/claude-fable-5": ModelSpec(
        "Claude Fable 5",
        1000000,
        "anthropic",
        "Anthropic's most capable generally available model for long-running agents",
        reasoning=ReasoningCapabilities(
            state="supported",
            effort_support="allowlist",
            supported_efforts=("low", "medium", "high", "xhigh", "max"),
            default_effort="low",
            supports_enabled=True,
        ),
        cost_per_1k_tokens={
            "input": Decimal("0.01"),
            "output": Decimal("0.05"),
            "cached": Decimal("0.001"),
            "cache_write": Decimal("0.0125"),
        },
        max_tokens=128000,
        default_temperature=1.0,
        min_temperature=1.0,
        max_temperature=1.0,
        supports_vision=True,
        thinking_mechanism="adaptive",
        supports_tools=True,
        supports_json_schema_response_format=True,
        supported_sampling_params=NO_SAMPLING_PARAMS,
        released_at="2026-06-09",
    ),
    "anthropic/claude-mythos-5": ModelSpec(
        "Claude Mythos 5",
        1000000,
        "anthropic",
        "Limited-availability Anthropic model for approved Project Glasswing customers",
        reasoning=ReasoningCapabilities(
            state="supported",
            effort_support="allowlist",
            supported_efforts=("low", "medium", "high", "xhigh", "max"),
            default_effort="low",
            supports_enabled=True,
        ),
        cost_per_1k_tokens={
            "input": Decimal("0.01"),
            "output": Decimal("0.05"),
            "cached": Decimal("0.001"),
            "cache_write": Decimal("0.0125"),
        },
        max_tokens=128000,
        default_temperature=1.0,
        min_temperature=1.0,
        max_temperature=1.0,
        supports_vision=True,
        thinking_mechanism="adaptive",
        supports_tools=True,
        supports_json_schema_response_format=True,
        supported_sampling_params=NO_SAMPLING_PARAMS,
        released_at="2026-06-09",
    ),
    # === Amazon Bedrock ===
    # Extended-thinking Claude models declare reasoning efforts so the chat
    # path enables Anthropic's native thinking channel. LiteLLM maps each
    # effort to a thinking budget_tokens value (low=1024, medium=2048,
    # high=4096, xhigh=8192, max=16384), and Anthropic requires
    # budget_tokens < max_tokens — each spec declares exactly the efforts
    # whose budgets fit under its max_tokens, which is LiteLLM's
    # max_output_tokens for the model. LiteLLM caps the Bedrock 3.7 Sonnet
    # route at 8192 output tokens (the direct anthropic/ route allows
    # 64000), so that spec cannot fit the "xhigh"/"max" budgets.
    "bedrock/anthropic.claude-sonnet-4-20250514-v1:0": ModelSpec(
        "Bedrock Claude Sonnet 4",
        200000,
        "bedrock",
        "Claude Sonnet 4 served through Amazon Bedrock",
        reasoning=ReasoningCapabilities(
            state="supported",
            effort_support="allowlist",
            supported_efforts=("none", "low", "medium", "high", "xhigh", "max"),
            supports_max_tokens=True,
            default_effort="low",
            supports_enabled=True,
            supports_disabled=True,
        ),
        cost_per_1k_tokens={
            "input": Decimal("0.003"),
            "output": Decimal("0.015"),
            "cached": Decimal("0.0003"),
            "cache_write": Decimal("0.00375"),
        },
        max_tokens=64000,
        default_temperature=0.7,
        max_temperature=1.0,
        supports_vision=True,
        supports_prompt_caching=True,
        supported_prompt_cache_ttls=frozenset({"5m"}),
        thinking_mechanism="budget",
        supports_tools=True,
        supports_json_schema_response_format=True,
        supported_sampling_params=ALL_SAMPLING_PARAMS,
        released_at="2025-05-22",
    ),
    "bedrock/anthropic.claude-3-7-sonnet-20250219-v1:0": ModelSpec(
        "Bedrock Claude 3.7 Sonnet",
        200000,
        "bedrock",
        "Claude 3.7 Sonnet served through Amazon Bedrock",
        reasoning=ReasoningCapabilities(
            state="supported",
            effort_support="allowlist",
            supported_efforts=("none", "low", "medium", "high"),
            supports_max_tokens=True,
            default_effort="low",
            supports_enabled=True,
            supports_disabled=True,
        ),
        cost_per_1k_tokens={
            "input": Decimal("0.003"),
            "output": Decimal("0.015"),
            "cached": Decimal("0.0003"),
            "cache_write": Decimal("0.00375"),
        },
        max_tokens=8192,
        default_temperature=0.7,
        max_temperature=1.0,
        supports_vision=True,
        supports_prompt_caching=True,
        supported_prompt_cache_ttls=frozenset({"5m"}),
        thinking_mechanism="budget",
        supports_tools=True,
        supports_json_schema_response_format=True,
        supported_sampling_params=ALL_SAMPLING_PARAMS,
        released_at="2025-02-24",
    ),
    # AWS never took Claude 3.5 Sonnet v2 prompt caching to GA — only
    # accounts grandfathered from the preview keep access — so this spec
    # leaves supports_prompt_caching off to avoid Converse rejections.
    "bedrock/anthropic.claude-3-5-sonnet-20241022-v2:0": ModelSpec(
        "Bedrock Claude 3.5 Sonnet",
        200000,
        "bedrock",
        "Claude 3.5 Sonnet v2 served through Amazon Bedrock",
        cost_per_1k_tokens={
            "input": Decimal("0.003"),
            "output": Decimal("0.015"),
            "cached": Decimal("0.0003"),
            "cache_write": Decimal("0.00375"),
        },
        max_tokens=8192,
        default_temperature=0.7,
        max_temperature=1.0,
        supports_vision=True,
        supports_tools=True,
        supports_json_schema_response_format=True,
        supported_sampling_params=ALL_SAMPLING_PARAMS,
        released_at="2024-10-22",
    ),
    "bedrock/anthropic.claude-3-5-haiku-20241022-v1:0": ModelSpec(
        "Bedrock Claude 3.5 Haiku",
        200000,
        "bedrock",
        "Claude 3.5 Haiku served through Amazon Bedrock",
        cost_per_1k_tokens={
            "input": Decimal("0.0008"),
            "output": Decimal("0.004"),
            "cached": Decimal("0.00008"),
            "cache_write": Decimal("0.001"),
        },
        max_tokens=8192,
        default_temperature=0.7,
        max_temperature=1.0,
        supports_vision=True,
        supports_tools=True,
        supports_json_schema_response_format=True,
        supports_prompt_caching=True,
        supported_prompt_cache_ttls=frozenset({"5m"}),
        supported_sampling_params=ALL_SAMPLING_PARAMS,
        released_at="2024-10-22",
    ),
    # === XAI Grok 3+ ===
    "xai/grok-3": ModelSpec(
        "Grok 3",
        131072,
        "xai",
        "XAI's advanced model with strong capabilities",
        cost_per_1k_tokens={
            "input": Decimal("0.003"),
            "output": Decimal("0.015"),
            "cached": Decimal("0.00075"),
            "cache_write": None,
        },
        max_tokens=8192,
        default_temperature=0.7,
        max_temperature=1.0,
        supports_vision=True,
        supports_tools=True,
        supports_json_schema_response_format=True,
        supported_sampling_params=ALL_SAMPLING_PARAMS,
        released_at="2025-04-03",
    ),
    "xai/grok-3-mini": ModelSpec(
        "Grok 3 Mini",
        131072,
        "xai",
        "Smaller, more efficient Grok 3",
        reasoning=ReasoningCapabilities(
            state="supported",
            effort_support="allowlist",
            supported_efforts=("low", "high"),
            default_effort="low",
            supports_enabled=True,
        ),
        cost_per_1k_tokens={
            "input": Decimal("0.0003"),
            "output": Decimal("0.0005"),
            "cached": Decimal("0.000075"),
            "cache_write": None,
        },
        max_tokens=8192,
        default_temperature=0.7,
        max_temperature=1.0,
        supports_vision=True,
        supports_tools=True,
        supports_json_schema_response_format=True,
        supported_sampling_params=ALL_SAMPLING_PARAMS,
        released_at="2025-04-03",
    ),
    "xai/grok-4": ModelSpec(
        "Grok 4",
        256000,
        "xai",
        "XAI's most capable reasoning model",
        cost_per_1k_tokens={
            "input": Decimal("0.003"),
            "output": Decimal("0.015"),
            "cached": Decimal("0.00075"),
            "cache_write": None,
        },
        max_tokens=8192,
        default_temperature=0.7,
        max_temperature=1.0,
        supports_vision=True,
        supports_tools=True,
        supports_json_schema_response_format=True,
        supported_sampling_params=ALL_SAMPLING_PARAMS,
        released_at="2025-07-09",
    ),
    "xai/grok-4.3": ModelSpec(
        "Grok 4.3",
        1000000,
        "xai",
        "xAI's recommended flagship model for agentic tool calling and instruction following",
        reasoning=ReasoningCapabilities(
            state="supported",
            effort_support="allowlist",
            supported_efforts=("none", "low", "medium", "high"),
            default_effort="low",
            supports_enabled=True,
            supports_disabled=True,
        ),
        cost_per_1k_tokens={
            "input": Decimal("0.00125"),
            "output": Decimal("0.0025"),
            "cached": Decimal("0.0002"),
            "cache_write": None,
        },
        max_tokens=8192,
        default_temperature=0.7,
        max_temperature=1.0,
        supports_vision=True,
        supports_tools=True,
        supports_json_schema_response_format=True,
        supported_sampling_params=ALL_SAMPLING_PARAMS,
        released_at="2026-05-15",
    ),
    "xai/grok-4.20": ModelSpec(
        "Grok 4.20",
        2000000,
        "xai",
        "High-context Grok 4.20 reasoning model",
        reasoning=ReasoningCapabilities(
            state="supported",
            effort_support="allowlist",
            supported_efforts=("low", "medium", "high"),
            default_effort="low",
            supports_enabled=True,
        ),
        cost_per_1k_tokens={
            "input": Decimal("0.00125"),
            "output": Decimal("0.0025"),
            "cached": Decimal("0.0002"),
            "cache_write": None,
        },
        max_tokens=8192,
        default_temperature=0.7,
        max_temperature=1.0,
        supports_tools=True,
        supports_json_schema_response_format=True,
        supported_sampling_params=ALL_SAMPLING_PARAMS,
        released_at="2026-03-10",
    ),
    "xai/grok-4.20-0309-reasoning": ModelSpec(
        "Grok 4.20 0309 Reasoning",
        2000000,
        "xai",
        "High-context Grok 4.20 reasoning model pinned to the 0309 release",
        reasoning=ReasoningCapabilities(
            state="supported",
            effort_support="allowlist",
            supported_efforts=("low", "medium", "high"),
            default_effort="low",
            supports_enabled=True,
        ),
        cost_per_1k_tokens={
            "input": Decimal("0.00125"),
            "output": Decimal("0.0025"),
            "cached": Decimal("0.0002"),
            "cache_write": None,
        },
        max_tokens=8192,
        default_temperature=0.7,
        max_temperature=1.0,
        supports_tools=True,
        supports_json_schema_response_format=True,
        supported_sampling_params=ALL_SAMPLING_PARAMS,
        released_at="2026-03-09",
    ),
    "xai/grok-4.20-non-reasoning": ModelSpec(
        "Grok 4.20 Non-Reasoning",
        2000000,
        "xai",
        "High-context Grok 4.20 model optimized for direct non-reasoning responses",
        cost_per_1k_tokens={
            "input": Decimal("0.00125"),
            "output": Decimal("0.0025"),
            "cached": Decimal("0.0002"),
            "cache_write": None,
        },
        max_tokens=8192,
        default_temperature=0.7,
        max_temperature=1.0,
        supports_tools=True,
        supports_json_schema_response_format=True,
        supported_sampling_params=ALL_SAMPLING_PARAMS,
        released_at="2026-03-10",
    ),
    "xai/grok-4.20-0309-non-reasoning": ModelSpec(
        "Grok 4.20 0309 Non-Reasoning",
        2000000,
        "xai",
        "High-context Grok 4.20 non-reasoning model pinned to the 0309 release",
        cost_per_1k_tokens={
            "input": Decimal("0.00125"),
            "output": Decimal("0.0025"),
            "cached": Decimal("0.0002"),
            "cache_write": None,
        },
        max_tokens=8192,
        default_temperature=0.7,
        max_temperature=1.0,
        supports_tools=True,
        supports_json_schema_response_format=True,
        supported_sampling_params=ALL_SAMPLING_PARAMS,
        released_at="2026-03-09",
    ),
    "xai/grok-4.20-multi-agent": ModelSpec(
        "Grok 4.20 Multi-Agent",
        2000000,
        "xai",
        "Beta high-context Grok model that coordinates multiple agents for deeper research",
        reasoning=ReasoningCapabilities(
            state="supported",
            effort_support="allowlist",
            supported_efforts=("low", "medium", "high", "xhigh"),
            default_effort="low",
            supports_enabled=True,
        ),
        cost_per_1k_tokens={
            "input": Decimal("0.00125"),
            "output": Decimal("0.0025"),
            "cached": Decimal("0.0002"),
            "cache_write": None,
        },
        max_tokens=8192,
        default_temperature=0.7,
        max_temperature=1.0,
        supports_tools=True,
        supports_json_schema_response_format=True,
        supported_sampling_params=ALL_SAMPLING_PARAMS,
        released_at="2026-03-10",
    ),
    "xai/grok-4.20-multi-agent-0309": ModelSpec(
        "Grok 4.20 Multi-Agent 0309",
        2000000,
        "xai",
        "Beta high-context Grok multi-agent model pinned to the 0309 release",
        reasoning=ReasoningCapabilities(
            state="supported",
            effort_support="allowlist",
            supported_efforts=("low", "medium", "high", "xhigh"),
            default_effort="low",
            supports_enabled=True,
        ),
        cost_per_1k_tokens={
            "input": Decimal("0.00125"),
            "output": Decimal("0.0025"),
            "cached": Decimal("0.0002"),
            "cache_write": None,
        },
        max_tokens=8192,
        default_temperature=0.7,
        max_temperature=1.0,
        supports_tools=True,
        supports_json_schema_response_format=True,
        supported_sampling_params=ALL_SAMPLING_PARAMS,
        released_at="2026-03-09",
    ),
    "xai/grok-4-1-fast-reasoning": ModelSpec(
        "Grok 4.1 Fast Reasoning",
        2000000,
        "xai",
        "Fast reasoning model with chain-of-thought for complex problems",
        cost_per_1k_tokens={
            "input": Decimal("0.0002"),
            "output": Decimal("0.0005"),
            "cached": Decimal("0.00005"),
            "cache_write": None,
        },
        max_tokens=8192,
        default_temperature=0.7,
        max_temperature=1.0,
        supports_vision=True,
        supports_tools=True,
        supports_json_schema_response_format=True,
        supported_sampling_params=ALL_SAMPLING_PARAMS,
        released_at="2025-11-19",
    ),
    "xai/grok-4-1-fast-non-reasoning": ModelSpec(
        "Grok 4.1 Fast",
        2000000,
        "xai",
        "Fast non-reasoning model optimized for speed and tool-calling",
        cost_per_1k_tokens={
            "input": Decimal("0.0002"),
            "output": Decimal("0.0005"),
            "cached": Decimal("0.00005"),
            "cache_write": None,
        },
        max_tokens=8192,
        default_temperature=0.7,
        max_temperature=1.0,
        supports_vision=True,
        supports_tools=True,
        supports_json_schema_response_format=True,
        supported_sampling_params=ALL_SAMPLING_PARAMS,
        released_at="2025-11-19",
    ),
    # === Google Gemini 2.5+ ===
    "gemini/gemini-3.1-pro-preview": ModelSpec(
        "Gemini 3.1 Pro Preview",
        1048576,
        "google",
        "Google's advanced Gemini 3 model for multimodal reasoning and agentic coding",
        reasoning=ReasoningCapabilities(
            state="supported",
            effort_support="allowlist",
            supported_efforts=("none", "low", "medium", "high"),
            default_effort="low",
            supports_enabled=True,
            supports_disabled=True,
        ),
        cost_per_1k_tokens={
            "input": Decimal("0.002"),
            "output": Decimal("0.012"),
            "cached": Decimal("0.0002"),
            "cache_write": None,
        },
        long_context_token_threshold=200000,
        long_context_cost_per_1k_tokens={
            "input": Decimal("0.004"),
            "output": Decimal("0.018"),
            "cached": Decimal("0.0004"),
            "cache_write": None,
        },
        max_tokens=65536,
        default_temperature=0.7,
        supports_vision=True,
        supports_tools=True,
        supports_json_schema_response_format=True,
        supported_sampling_params=ALL_SAMPLING_PARAMS,
        released_at="2026-02-19",
    ),
    "gemini/gemini-3-flash-preview": ModelSpec(
        "Gemini 3 Flash Preview",
        1048576,
        "google",
        "Fast Gemini 3 with superior search and grounding",
        reasoning=ReasoningCapabilities(
            state="supported",
            effort_support="allowlist",
            supported_efforts=("none", "low", "medium", "high"),
            default_effort="low",
            supports_enabled=True,
            supports_disabled=True,
        ),
        cost_per_1k_tokens={
            "input": Decimal("0.0005"),
            "output": Decimal("0.003"),
            "cached": Decimal("0.00005"),
            "cache_write": None,
        },
        max_tokens=65535,
        default_temperature=0.7,
        supports_vision=True,
        supports_tools=True,
        supports_json_schema_response_format=True,
        supported_sampling_params=ALL_SAMPLING_PARAMS,
        released_at="2025-12-17",
    ),
    "gemini/gemini-3.5-flash": ModelSpec(
        "Gemini 3.5 Flash",
        1048576,
        "google",
        "Google's most intelligent Flash model for sustained agentic and coding workflows",
        reasoning=ReasoningCapabilities(
            state="supported",
            effort_support="allowlist",
            supported_efforts=("none", "low", "medium", "high"),
            default_effort="low",
            supports_enabled=True,
            supports_disabled=True,
        ),
        cost_per_1k_tokens={
            "input": Decimal("0.0015"),
            "output": Decimal("0.009"),
            "cached": Decimal("0.00015"),
            "cache_write": None,
        },
        max_tokens=65535,
        default_temperature=0.7,
        supports_vision=True,
        supports_tools=True,
        supports_json_schema_response_format=True,
        supported_sampling_params=ALL_SAMPLING_PARAMS,
        released_at="2026-05-19",
    ),
    "gemini/gemini-3.1-flash-lite": ModelSpec(
        "Gemini 3.1 Flash-Lite",
        1048576,
        "google",
        "Cost-efficient Gemini 3.1 model for high-volume agentic tasks",
        reasoning=ReasoningCapabilities(
            state="supported",
            effort_support="allowlist",
            supported_efforts=("none", "low", "medium", "high"),
            default_effort="low",
            supports_enabled=True,
            supports_disabled=True,
        ),
        cost_per_1k_tokens={
            "input": Decimal("0.00025"),
            "output": Decimal("0.0015"),
            "cached": Decimal("0.000025"),
            "cache_write": None,
        },
        max_tokens=65536,
        default_temperature=0.7,
        supports_vision=True,
        supports_tools=True,
        supports_json_schema_response_format=True,
        supported_sampling_params=ALL_SAMPLING_PARAMS,
        released_at="2026-03-03",
    ),
    "gemini/gemini-2.5-pro": ModelSpec(
        "Gemini 2.5 Pro",
        1048576,
        "google",
        "Google's state-of-the-art multipurpose model",
        reasoning=ReasoningCapabilities(
            state="supported",
            effort_support="allowlist",
            supported_efforts=("none", "low", "medium", "high"),
            default_effort="low",
            supports_enabled=True,
            supports_disabled=True,
        ),
        cost_per_1k_tokens={
            "input": Decimal("0.00125"),
            "output": Decimal("0.01"),
            "cached": Decimal("0.000125"),
            "cache_write": None,
        },
        long_context_token_threshold=200000,
        long_context_cost_per_1k_tokens={
            "input": Decimal("0.0025"),
            "output": Decimal("0.015"),
            "cached": Decimal("0.00025"),
            "cache_write": None,
        },
        max_tokens=65535,
        default_temperature=0.7,
        supports_vision=True,
        supports_tools=True,
        supports_json_schema_response_format=True,
        supported_sampling_params=ALL_SAMPLING_PARAMS,
        released_at="2025-06-17",
    ),
    "gemini/gemini-2.5-flash": ModelSpec(
        "Gemini 2.5 Flash",
        1048576,
        "google",
        "Hybrid reasoning model with 1M context and thinking budgets",
        reasoning=ReasoningCapabilities(
            state="supported",
            effort_support="allowlist",
            supported_efforts=("none", "low", "medium", "high"),
            default_effort="low",
            supports_enabled=True,
            supports_disabled=True,
        ),
        cost_per_1k_tokens={
            "input": Decimal("0.0003"),
            "output": Decimal("0.0025"),
            "cached": Decimal("0.00003"),
            "cache_write": None,
        },
        max_tokens=65535,
        default_temperature=0.7,
        supports_vision=True,
        supports_tools=True,
        supports_json_schema_response_format=True,
        supported_sampling_params=ALL_SAMPLING_PARAMS,
        released_at="2025-06-17",
    ),
    "gemini/gemini-2.5-flash-lite": ModelSpec(
        "Gemini 2.5 Flash-Lite",
        1048576,
        "google",
        "Most cost-effective Gemini model for scale",
        reasoning=ReasoningCapabilities(
            state="supported",
            effort_support="allowlist",
            supported_efforts=("none", "low", "medium", "high"),
            default_effort="low",
            supports_enabled=True,
            supports_disabled=True,
        ),
        cost_per_1k_tokens={
            "input": Decimal("0.0001"),
            "output": Decimal("0.0004"),
            "cached": Decimal("0.00001"),
            "cache_write": None,
        },
        max_tokens=65535,
        default_temperature=0.7,
        supports_vision=True,
        supports_tools=True,
        supports_json_schema_response_format=True,
        supported_sampling_params=ALL_SAMPLING_PARAMS,
        released_at="2025-07-22",
    ),
    # === OpenRouter curated chat routes ===
    # OpenRouter is a router provider: the nested slug after openrouter/ names
    # the upstream model route, but the credential and billing provider remains
    # "openrouter". These v1 specs intentionally do not declare reasoning
    # efforts or Anthropic thinking mechanisms until each route has explicit
    # compatibility coverage.
    "openrouter/openai/gpt-5.4": ModelSpec(
        "OpenAI GPT-5.4",
        1050000,
        OPENROUTER_PROVIDER_ID,
        "GPT-5.4 routed through OpenRouter",
        cost_per_1k_tokens={
            "input": Decimal("0.0025"),
            "output": Decimal("0.015"),
            "cached": Decimal("0.00025"),
            "cache_write": None,
        },
        max_tokens=128000,
        default_temperature=1.0,
        min_temperature=1.0,
        max_temperature=1.0,
        supports_vision=True,
        supports_tools=True,
        supports_json_schema_response_format=True,
        supported_sampling_params=ALL_SAMPLING_PARAMS,
        released_at="2026-03-05",
    ),
    "openrouter/openai/gpt-5.4-mini": ModelSpec(
        "OpenAI GPT-5.4 mini",
        400000,
        OPENROUTER_PROVIDER_ID,
        "GPT-5.4 mini routed through OpenRouter",
        cost_per_1k_tokens={
            "input": Decimal("0.00075"),
            "output": Decimal("0.0045"),
            "cached": Decimal("0.000075"),
            "cache_write": None,
        },
        max_tokens=128000,
        default_temperature=1.0,
        min_temperature=1.0,
        max_temperature=1.0,
        supports_vision=True,
        supports_tools=True,
        supports_json_schema_response_format=True,
        supported_sampling_params=ALL_SAMPLING_PARAMS,
        released_at="2026-03-17",
    ),
    "openrouter/openai/gpt-5.4-nano": ModelSpec(
        "OpenAI GPT-5.4 nano",
        400000,
        OPENROUTER_PROVIDER_ID,
        "GPT-5.4 nano routed through OpenRouter",
        cost_per_1k_tokens={
            "input": Decimal("0.0002"),
            "output": Decimal("0.00125"),
            "cached": Decimal("0.00002"),
            "cache_write": None,
        },
        max_tokens=128000,
        default_temperature=1.0,
        min_temperature=1.0,
        max_temperature=1.0,
        supports_vision=True,
        supports_tools=True,
        supports_json_schema_response_format=True,
        supported_sampling_params=ALL_SAMPLING_PARAMS,
        released_at="2026-03-17",
    ),
    "openrouter/anthropic/claude-opus-4.8": ModelSpec(
        "Anthropic Claude Opus 4.8",
        1000000,
        OPENROUTER_PROVIDER_ID,
        "Claude Opus 4.8 routed through OpenRouter",
        cost_per_1k_tokens={
            "input": Decimal("0.005"),
            "output": Decimal("0.025"),
            "cached": Decimal("0.0005"),
            "cache_write": Decimal("0.00625"),
        },
        max_tokens=128000,
        default_temperature=0.7,
        max_temperature=1.0,
        supports_vision=True,
        supports_tools=True,
        supports_json_schema_response_format=True,
        supported_sampling_params=NO_SAMPLING_PARAMS,
        released_at="2026-05-28",
    ),
    "openrouter/anthropic/claude-sonnet-4.6": ModelSpec(
        "Anthropic Claude Sonnet 4.6",
        1000000,
        OPENROUTER_PROVIDER_ID,
        "Claude Sonnet 4.6 routed through OpenRouter",
        cost_per_1k_tokens={
            "input": Decimal("0.003"),
            "output": Decimal("0.015"),
            "cached": Decimal("0.0003"),
            "cache_write": Decimal("0.00375"),
        },
        max_tokens=128000,
        default_temperature=0.7,
        max_temperature=1.0,
        supports_vision=True,
        supports_tools=True,
        supports_json_schema_response_format=True,
        supported_sampling_params=ALL_SAMPLING_PARAMS,
        released_at="2026-02-17",
    ),
    "openrouter/anthropic/claude-haiku-4.5": ModelSpec(
        "Anthropic Claude Haiku 4.5",
        200000,
        OPENROUTER_PROVIDER_ID,
        "Claude Haiku 4.5 routed through OpenRouter",
        cost_per_1k_tokens={
            "input": Decimal("0.001"),
            "output": Decimal("0.005"),
            "cached": Decimal("0.0001"),
            "cache_write": Decimal("0.00125"),
        },
        max_tokens=64000,
        default_temperature=0.7,
        max_temperature=1.0,
        supports_vision=True,
        supports_tools=True,
        supports_json_schema_response_format=True,
        supported_sampling_params=ALL_SAMPLING_PARAMS,
        released_at="2025-10-15",
    ),
    "openrouter/google/gemini-3.1-pro-preview": ModelSpec(
        "Google Gemini 3.1 Pro Preview",
        1048576,
        OPENROUTER_PROVIDER_ID,
        "Gemini 3.1 Pro Preview routed through OpenRouter",
        cost_per_1k_tokens={
            "input": Decimal("0.002"),
            "output": Decimal("0.012"),
            "cached": Decimal("0.0002"),
            "cache_write": Decimal("0.000375"),
        },
        max_tokens=65536,
        default_temperature=0.7,
        supports_vision=True,
        supports_tools=True,
        supports_json_schema_response_format=True,
        supported_sampling_params=ALL_SAMPLING_PARAMS,
        released_at="2026-02-19",
    ),
    "openrouter/google/gemini-3.5-flash": ModelSpec(
        "Google Gemini 3.5 Flash",
        1048576,
        OPENROUTER_PROVIDER_ID,
        "Gemini 3.5 Flash routed through OpenRouter",
        cost_per_1k_tokens={
            "input": Decimal("0.0015"),
            "output": Decimal("0.009"),
            "cached": Decimal("0.00015"),
            "cache_write": Decimal("0.000083333333"),
        },
        max_tokens=65536,
        default_temperature=0.7,
        supports_vision=True,
        supports_tools=True,
        supports_json_schema_response_format=True,
        supported_sampling_params=ALL_SAMPLING_PARAMS,
        released_at="2026-05-19",
    ),
    "openrouter/x-ai/grok-4.3": ModelSpec(
        "xAI Grok 4.3",
        1000000,
        OPENROUTER_PROVIDER_ID,
        "Grok 4.3 routed through OpenRouter",
        cost_per_1k_tokens={
            "input": Decimal("0.00125"),
            "output": Decimal("0.0025"),
            "cached": Decimal("0.0002"),
            "cache_write": None,
        },
        default_temperature=0.7,
        max_temperature=1.0,
        supports_vision=True,
        supports_tools=True,
        supports_json_schema_response_format=True,
        supported_sampling_params=ALL_SAMPLING_PARAMS,
        released_at="2026-05-15",
    ),
    "openrouter/poolside/laguna-s-2.1": ModelSpec(
        "Poolside Laguna S 2.1",
        1048576,
        OPENROUTER_PROVIDER_ID,
        "Poolside's coding model routed through OpenRouter",
        cost_per_1k_tokens={
            "input": Decimal("0.00009"),
            "output": Decimal("0.00018"),
            "cached": Decimal("0.000009"),
            "cache_write": None,
        },
        max_tokens=131072,
        default_temperature=0.7,
        supports_tools=True,
        supported_sampling_params=ALL_SAMPLING_PARAMS,
        released_at="2026-07-21",
    ),
    "openrouter/thinkingmachines/inkling": ModelSpec(
        "Thinking Machines Inkling",
        1048576,
        OPENROUTER_PROVIDER_ID,
        "Thinking Machines' multimodal model routed through OpenRouter",
        cost_per_1k_tokens={
            "input": Decimal("0.00095"),
            "output": Decimal("0.00405"),
            "cached": Decimal("0.00016"),
            "cache_write": None,
        },
        default_temperature=0.7,
        supports_vision=True,
        supports_tools=True,
        supported_sampling_params=ALL_SAMPLING_PARAMS,
        released_at="2026-07-17",
    ),
    "openrouter/moonshotai/kimi-k3": ModelSpec(
        "MoonshotAI Kimi K3",
        1048576,
        OPENROUTER_PROVIDER_ID,
        "MoonshotAI's multimodal model routed through OpenRouter",
        cost_per_1k_tokens={
            "input": Decimal("0.003"),
            "output": Decimal("0.015"),
            "cached": Decimal("0.0003"),
            "cache_write": None,
        },
        default_temperature=0.7,
        supports_vision=True,
        supports_tools=True,
        supports_json_schema_response_format=True,
        supported_sampling_params=ALL_SAMPLING_PARAMS,
        released_at="2026-07-16",
    ),
    "openrouter/meta/muse-spark-1.1": ModelSpec(
        "Meta Muse Spark 1.1",
        1048576,
        OPENROUTER_PROVIDER_ID,
        "Meta's multimodal model routed through OpenRouter",
        cost_per_1k_tokens={
            "input": Decimal("0.00125"),
            "output": Decimal("0.00425"),
            "cached": Decimal("0.00015"),
            "cache_write": None,
        },
        default_temperature=0.7,
        supports_vision=True,
        supports_tools=True,
        supports_json_schema_response_format=True,
        supported_sampling_params=ALL_SAMPLING_PARAMS,
        released_at="2026-07-16",
    ),
    "openrouter/cohere/north-mini-code:free": ModelSpec(
        "Cohere North Mini Code (free)",
        256000,
        OPENROUTER_PROVIDER_ID,
        "Cohere's code model routed through OpenRouter's free tier",
        cost_per_1k_tokens={"input": Decimal("0.0"), "output": Decimal("0.0"), "cached": None, "cache_write": None},
        max_tokens=64000,
        default_temperature=0.7,
        supports_tools=True,
        supported_sampling_params=ALL_SAMPLING_PARAMS,
        released_at="2026-06-17",
    ),
    "openrouter/z-ai/glm-5.2": ModelSpec(
        "Z.ai GLM 5.2",
        1048576,
        OPENROUTER_PROVIDER_ID,
        "Z.ai's GLM 5.2 model routed through OpenRouter",
        cost_per_1k_tokens={
            "input": Decimal("0.000966"),
            "output": Decimal("0.003036"),
            "cached": Decimal("0.0001932"),
            "cache_write": None,
        },
        max_tokens=131072,
        default_temperature=0.7,
        supports_tools=True,
        supports_json_schema_response_format=True,
        supported_sampling_params=ALL_SAMPLING_PARAMS,
        released_at="2026-06-16",
    ),
    "openrouter/minimax/minimax-m3": ModelSpec(
        "MiniMax M3",
        1048576,
        OPENROUTER_PROVIDER_ID,
        "MiniMax's multimodal model routed through OpenRouter",
        cost_per_1k_tokens={
            "input": Decimal("0.0003"),
            "output": Decimal("0.0012"),
            "cached": Decimal("0.00006"),
            "cache_write": None,
        },
        max_tokens=512000,
        default_temperature=0.7,
        supports_vision=True,
        supports_tools=True,
        supports_json_schema_response_format=True,
        supported_sampling_params=ALL_SAMPLING_PARAMS,
        released_at="2026-05-31",
    ),
    "openrouter/qwen/qwen3.7-max": ModelSpec(
        "Qwen3.7 Max",
        1000000,
        OPENROUTER_PROVIDER_ID,
        "Qwen's Qwen3.7 Max model routed through OpenRouter",
        cost_per_1k_tokens={
            "input": Decimal("0.001475"),
            "output": Decimal("0.004425"),
            "cached": Decimal("0.000295"),
            "cache_write": Decimal("0.00184375"),
        },
        max_tokens=65536,
        default_temperature=0.7,
        supports_tools=True,
        supports_json_schema_response_format=True,
        supported_sampling_params=ALL_SAMPLING_PARAMS,
        released_at="2026-05-21",
    ),
    "openrouter/deepseek/deepseek-v4-pro": ModelSpec(
        "DeepSeek V4 Pro",
        1048576,
        OPENROUTER_PROVIDER_ID,
        "DeepSeek's V4 Pro model routed through OpenRouter",
        cost_per_1k_tokens={
            "input": Decimal("0.000413772"),
            "output": Decimal("0.000827544"),
            "cached": Decimal("0.000034481"),
            "cache_write": None,
        },
        max_tokens=384000,
        default_temperature=0.7,
        supports_tools=True,
        supports_json_schema_response_format=True,
        supported_sampling_params=ALL_SAMPLING_PARAMS,
        released_at="2026-04-24",
    ),
    "openrouter/deepseek/deepseek-v4-flash": ModelSpec(
        "DeepSeek V4 Flash",
        1048576,
        OPENROUTER_PROVIDER_ID,
        "DeepSeek's V4 Flash model routed through OpenRouter",
        cost_per_1k_tokens={
            "input": Decimal("0.00005866"),
            "output": Decimal("0.00011732"),
            "cached": Decimal("0.000011732"),
            "cache_write": None,
        },
        default_temperature=0.7,
        supports_tools=True,
        supports_json_schema_response_format=True,
        supported_sampling_params=ALL_SAMPLING_PARAMS,
        released_at="2026-04-24",
    ),
    "openrouter/nvidia/nemotron-3-nano-30b-a3b:free": ModelSpec(
        "NVIDIA Nemotron 3 Nano 30B A3B (free)",
        256000,
        OPENROUTER_PROVIDER_ID,
        "NVIDIA's Nemotron 3 Nano model routed through OpenRouter's free tier",
        cost_per_1k_tokens={"input": Decimal("0.0"), "output": Decimal("0.0"), "cached": None, "cache_write": None},
        default_temperature=0.7,
        supports_tools=True,
        supported_sampling_params=ALL_SAMPLING_PARAMS,
        released_at="2025-12-14",
    ),
    "openrouter/mistralai/mistral-large-2512": ModelSpec(
        "Mistral Large 3 2512",
        262144,
        OPENROUTER_PROVIDER_ID,
        "Mistral Large 3 routed through OpenRouter",
        cost_per_1k_tokens={
            "input": Decimal("0.0005"),
            "output": Decimal("0.0015"),
            "cached": Decimal("0.00005"),
            "cache_write": None,
        },
        default_temperature=0.7,
        supports_vision=True,
        supports_tools=True,
        supports_json_schema_response_format=True,
        supported_sampling_params=ALL_SAMPLING_PARAMS,
        released_at="2025-12-01",
    ),
    "openrouter/mistralai/codestral-2508": ModelSpec(
        "Mistral Codestral 2508",
        256000,
        OPENROUTER_PROVIDER_ID,
        "Mistral's Codestral model routed through OpenRouter",
        cost_per_1k_tokens={
            "input": Decimal("0.0003"),
            "output": Decimal("0.0009"),
            "cached": Decimal("0.00003"),
            "cache_write": None,
        },
        default_temperature=0.7,
        supports_tools=True,
        supports_json_schema_response_format=True,
        supported_sampling_params=ALL_SAMPLING_PARAMS,
        released_at="2025-08-01",
    ),
    "openrouter/qwen/qwen3-235b-a22b-thinking-2507": ModelSpec(
        "Qwen3 235B A22B Thinking 2507",
        262144,
        OPENROUTER_PROVIDER_ID,
        "Qwen's Qwen3 thinking model routed through OpenRouter",
        cost_per_1k_tokens={
            "input": Decimal("0.00023"),
            "output": Decimal("0.0023"),
            "cached": None,
            "cache_write": None,
        },
        max_tokens=32768,
        default_temperature=0.7,
        supports_tools=True,
        # OpenRouter documents this as a thinking model with the provider
        # reasoning object; its effort selector is gateway-normalized rather
        # than a route-specific allowlist.
        reasoning=ReasoningCapabilities(
            state="supported",
            effort_support="all",
            supports_max_tokens=True,
            supports_enabled=True,
            supports_disabled=True,
        ),
        supported_sampling_params=ALL_SAMPLING_PARAMS,
        released_at="2025-07-25",
    ),
    "openrouter/google/gemma-3-27b-it": ModelSpec(
        "Google Gemma 3 27B",
        262144,
        OPENROUTER_PROVIDER_ID,
        "Google's Gemma 3 model routed through OpenRouter",
        cost_per_1k_tokens={
            "input": Decimal("0.00008"),
            "output": Decimal("0.00045"),
            "cached": Decimal("0.00004"),
            "cache_write": None,
        },
        max_tokens=131072,
        default_temperature=0.7,
        supports_vision=True,
        supports_tools=True,
        supports_json_schema_response_format=True,
        supported_sampling_params=ALL_SAMPLING_PARAMS,
        released_at="2025-03-12",
    ),
    "openrouter/meta-llama/llama-3.3-70b-instruct": ModelSpec(
        "Meta Llama 3.3 70B Instruct",
        131072,
        OPENROUTER_PROVIDER_ID,
        "Llama 3.3 70B Instruct routed through OpenRouter",
        cost_per_1k_tokens={
            "input": Decimal("0.0001"),
            "output": Decimal("0.00032"),
            "cached": None,
            "cache_write": None,
        },
        max_tokens=16384,
        default_temperature=0.7,
        max_temperature=1.0,
        supports_tools=True,
        supports_json_schema_response_format=True,
        supported_sampling_params=ALL_SAMPLING_PARAMS,
        released_at="2024-12-06",
    ),
    "openrouter/openai/gpt-oss-safeguard-20b": ModelSpec(
        "OpenAI gpt-oss-safeguard 20B",
        131072,
        OPENROUTER_PROVIDER_ID,
        "OpenAI gpt-oss-safeguard 20B routed through OpenRouter for policy-native safety classification",
        cost_per_1k_tokens={
            "input": Decimal("0.000075"),
            "output": Decimal("0.0003"),
            "cached": Decimal("0.0000375"),
            "cache_write": None,
        },
        max_tokens=4096,
        default_temperature=0.1,
        min_temperature=0.0,
        max_temperature=1.0,
        supports_tools=True,
        supports_json_schema_response_format=True,
        supported_sampling_params=ALL_SAMPLING_PARAMS,
        released_at="2025-10-29",
    ),
}

_SUPPORTED_MODEL_ID_VALUES: tuple[str, ...] = tuple(_CANONICAL_REGISTRY.keys())
_PROVIDER_DISPLAY_ORDER: tuple[str, ...] = ("openai", "anthropic", "bedrock", "xai", "google", "openrouter")
_PROVIDER_DISPLAY_ORDER_INDEX = {provider: index for index, provider in enumerate(_PROVIDER_DISPLAY_ORDER)}
_MODEL_CATEGORY_DISPLAY_ORDER = {"chat": 0, "embedding": 1, "rerank": 2}


def _validate_default_reasoning_effort_contract(specs: Mapping[str, ModelSpec], *, source: str) -> None:
    invalid = sorted(
        model_id
        for model_id, spec in specs.items()
        if spec.reasoning is not None
        and spec.reasoning.state in {"supported", "mandatory"}
        and spec.provider != OPENROUTER_PROVIDER_ID
        and (
            spec.reasoning.default_effort is None
            or (
                spec.reasoning.effort_support == "allowlist"
                and spec.reasoning.default_effort not in spec.reasoning.supported_efforts
            )
        )
    )
    if invalid:
        raise ValueError(
            f"{source} reasoning-capable models must resolve a default reasoning effort: {', '.join(invalid)}"
        )


def validate_model_specs(specs: Mapping[str, ModelSpec], *, source: str) -> None:
    """Validate model-spec invariants shared by core and extension registries."""
    _validate_default_reasoning_effort_contract(specs, source=source)


_validate_default_reasoning_effort_contract(_CANONICAL_REGISTRY, source="Code registry")


def _openai_release_snapshot_aliases(model_id: str, spec: ModelSpec) -> tuple[str, ...]:
    """Return provider response aliases for OpenAI dated snapshot names."""
    provider, bare_model_id = model_id.split("/", 1)
    if provider != "openai" or not bare_model_id.startswith("gpt-") or not spec.released_at:
        return ()
    snapshot_id = f"{bare_model_id}-{spec.released_at}"
    return (snapshot_id, f"{provider}/{snapshot_id}")


def _dated_release_alias(model_id: str) -> str | None:
    """Return a provider-qualified alias for a dated canonical snapshot ID."""
    provider, bare_model_id = model_id.split("/", 1)
    base_model_id, separator, date_suffix = bare_model_id.rpartition("-")
    alias = f"{provider}/{base_model_id}"
    if separator and len(date_suffix) == 8 and date_suffix.isdigit() and alias not in _CANONICAL_REGISTRY:
        return alias
    return None


# Build the lookup registry: both canonical "provider/model" and bare "model"
# keys point to the same ModelSpec.
MODEL_REGISTRY: dict[str, ModelSpec] = {}
_MODEL_ID_ALIASES: dict[str, str] = {}
for _key, _spec in _CANONICAL_REGISTRY.items():
    MODEL_REGISTRY[_key] = _spec
    _bare = _key.split("/", 1)[1]
    if "/" not in _bare and _bare not in MODEL_REGISTRY:
        MODEL_REGISTRY[_bare] = _spec
        _MODEL_ID_ALIASES[_bare] = _key

    # Some OpenAI paths surface concrete snapshot IDs (for example,
    # "gpt-5.4-mini-2026-03-17") around runtime calls and usage metadata.
    # Keep those aliases lookup-only so public supported-model lists remain
    # canonical.
    for _alias in _openai_release_snapshot_aliases(_key, _spec):
        _MODEL_ID_ALIASES.setdefault(_alias, _key)
    if _alias := _dated_release_alias(_key):
        # LiteLLM commonly publishes both a friendly provider alias and its
        # dated snapshot. Keep the dated code-owned identity canonical without
        # adding another supported-model entry.
        _MODEL_ID_ALIASES.setdefault(_alias, _key)


# Catalog overlay installed by framework.llm.model_catalog:
#
# - _SPEC_OVERRIDES: refreshed facts for code-owned canonical ids.
# - _CATALOG_REGISTRY: provider-qualified models discovered from trusted live
#   catalogs. They can appear in the live AgentFlow catalog after runtime
#   eligibility checks, but are not added to the static supported/default allowlist.
#
# get_model_spec consults both after alias resolution. get_supported_model_ids,
# is_supported_model, and SupportedModelId remain the curated code-owned surface.
_SPEC_OVERRIDES: dict[str, ModelSpec] = {}
_CATALOG_REGISTRY: dict[str, ModelSpec] = {}
_CATALOG_AVAILABLE_MODEL_IDS: frozenset[str] | None = None
# Fail closed: no user-facing catalog list is served until a live or persisted
# snapshot is applied. Only the ASGI lifespan and the catalog service flip this.
_CATALOG_READY = False
_INITIAL_CATALOG_REFRESH_COMPLETE = True
_OVERRIDE_SNAPSHOT_ID: str | None = None


def _extension_model_specs() -> dict[str, ModelSpec]:
    from framework.extensions.contributions import extension_contribution_registry

    return extension_contribution_registry.platform_model_specs()


def _platform_model_replacements() -> dict[str, str]:
    from framework.extensions.contributions import extension_contribution_registry

    return extension_contribution_registry.platform_model_replacements()


def _code_model_specs() -> dict[str, ModelSpec]:
    return {**_CANONICAL_REGISTRY, **_extension_model_specs()}


def is_provider_qualified_catalog_model_id(model_id: object) -> bool:
    if not isinstance(model_id, str) or not model_id or model_id != model_id.strip():
        return False
    if any(char.isspace() for char in model_id):
        return False
    provider, separator, route_id = model_id.partition("/")
    if separator != "/" or not provider or not route_id:
        return False
    return provider[0].isalpha() and all(char.islower() or char.isdigit() or char in {"_", "-"} for char in provider)


def set_spec_overrides(overrides: dict[str, ModelSpec], *, snapshot_id: str) -> None:
    """Install catalog-refreshed code-owned specs, replacing any previously installed set.

    Args:
        overrides: Full ``ModelSpec`` replacements keyed by canonical id.
        snapshot_id: Identifier of the catalog snapshot the overrides came
            from; surfaced via :func:`get_active_catalog_snapshot_id` so
            billing can stamp it as the pricing version.

    Raises:
        ValueError: If a key is not a canonical registry id. Fail loud — an
            unknown key means the catalog normalized against a stale registry.
    """
    set_catalog_model_specs(overrides=overrides, discovered={}, snapshot_id=snapshot_id)


def set_catalog_model_specs(
    *,
    overrides: dict[str, ModelSpec],
    discovered: dict[str, ModelSpec],
    snapshot_id: str,
    available_model_ids: Iterable[str] | None = None,
) -> None:
    """Install one complete catalog view: live availability plus metadata overlays.

    ``available_model_ids`` is the exact live provider set assembled by the
    catalog sources. Provider APIs own existence; LiteLLM and provider APIs
    contribute metadata. Static registry entries only contribute metadata for
    IDs in that live set, while discovered IDs do not become code-owned
    defaults.
    """
    available_ids = validate_catalog_model_specs(
        overrides=overrides,
        discovered=discovered,
        available_model_ids=available_model_ids,
    )
    global _SPEC_OVERRIDES, _CATALOG_REGISTRY, _CATALOG_AVAILABLE_MODEL_IDS
    global _CATALOG_READY, _OVERRIDE_SNAPSHOT_ID
    _SPEC_OVERRIDES = dict(overrides)
    _CATALOG_REGISTRY = dict(discovered)
    _CATALOG_AVAILABLE_MODEL_IDS = available_ids
    _CATALOG_READY = True
    _OVERRIDE_SNAPSHOT_ID = snapshot_id


def validate_catalog_model_specs(
    *,
    overrides: Mapping[str, ModelSpec],
    discovered: Mapping[str, ModelSpec],
    available_model_ids: Iterable[str] | None = None,
) -> frozenset[str] | None:
    """Validate a complete catalog view without mutating the process registry."""
    code_model_ids = set(_code_model_specs())
    unknown_overrides = sorted(set(overrides) - code_model_ids)
    if unknown_overrides:
        raise ValueError(f"Spec overrides reference unknown canonical model ids: {', '.join(unknown_overrides)}")
    duplicate_discovered = sorted(
        model_id
        for model_id in discovered
        if model_id in code_model_ids or get_canonical_model_id(model_id) in code_model_ids
    )
    if duplicate_discovered:
        raise ValueError(
            f"Discovered specs duplicate code-owned canonical model ids: {', '.join(duplicate_discovered)}"
        )
    invalid_discovered = sorted(
        model_id if isinstance(model_id, str) else repr(model_id)
        for model_id in discovered
        if not is_provider_qualified_catalog_model_id(model_id)
    )
    if invalid_discovered:
        raise ValueError(f"Discovered specs must use exact provider-qualified ids: {', '.join(invalid_discovered)}")
    if available_model_ids is None:
        # Direct registry injection remains useful for focused tests and
        # runtime-only callers. Production catalog refreshes always pass the
        # explicit live LiteLLM set below.
        available_ids: frozenset[str] | None = None
    else:
        available_ids = frozenset(available_model_ids)
        invalid_available = sorted(
            model_id if isinstance(model_id, str) else repr(model_id)
            for model_id in available_ids
            if not is_provider_qualified_catalog_model_id(model_id)
            or (get_canonical_model_id(model_id) is not None and get_canonical_model_id(model_id) != model_id)
        )
        if invalid_available:
            raise ValueError(
                f"Available model ids must be exact provider-qualified ids: {', '.join(invalid_available)}"
            )
    _validate_default_reasoning_effort_contract(overrides, source="Catalog overrides")
    _validate_default_reasoning_effort_contract(discovered, source="Discovered catalog")
    return available_ids


def clear_spec_overrides() -> None:
    """Remove the catalog overlay so lookups serve the code registry only."""
    global _SPEC_OVERRIDES, _CATALOG_REGISTRY, _CATALOG_AVAILABLE_MODEL_IDS
    global _CATALOG_READY, _OVERRIDE_SNAPSHOT_ID
    _SPEC_OVERRIDES = {}
    _CATALOG_REGISTRY = {}
    _CATALOG_AVAILABLE_MODEL_IDS = None
    _CATALOG_READY = False
    _OVERRIDE_SNAPSHOT_ID = None


def set_model_catalog_ready(ready: bool) -> None:
    """Gate user-facing catalog lists until a live or persisted snapshot is applied."""
    global _CATALOG_READY
    _CATALOG_READY = ready


def set_initial_catalog_refresh_complete(complete: bool) -> None:
    """Track the one startup window during which background work must wait."""
    global _INITIAL_CATALOG_REFRESH_COMPLETE
    _INITIAL_CATALOG_REFRESH_COMPLETE = complete


def is_initial_catalog_refresh_complete() -> bool:
    return _INITIAL_CATALOG_REFRESH_COMPLETE


def is_model_catalog_ready() -> bool:
    """Return whether the live model catalog is available for policy checks."""
    return _CATALOG_READY


def get_active_catalog_snapshot_id() -> str | None:
    """Return the snapshot id of the installed catalog overlay, if any."""
    return _OVERRIDE_SNAPSHOT_ID


def get_code_model_spec(canonical_id: str) -> ModelSpec:
    """Return the code-owned spec for a canonical id, ignoring any overlay.

    Raises:
        KeyError: If ``canonical_id`` is not a canonical registry key.
    """
    return _code_model_specs()[canonical_id]


_OPENAI_COMPLETE_BATCH_RATE_MODELS = frozenset({"openai/gpt-5.6-sol", "openai/gpt-5.6-terra", "openai/gpt-5.6-luna"})
_GOOGLE_STANDARD_CACHE_BATCH_MODELS = frozenset(
    {
        "gemini/gemini-3.1-pro-preview",
        "gemini/gemini-3-flash-preview",
        "gemini/gemini-2.5-pro",
        "gemini/gemini-2.5-flash",
        "gemini/gemini-2.5-flash-lite",
    }
)


def get_published_batch_rates(model_id: str) -> tuple[RateTable | None, RateTable | None]:
    """Return only complete batch tables justified by first-party pricing sources."""
    spec = get_code_model_spec(model_id)
    standard = spec.cost_per_1k_tokens
    long_context = spec.long_context_cost_per_1k_tokens
    if standard is None:
        return None, None

    if spec.provider == "openai" and model_id not in _OPENAI_COMPLETE_BATCH_RATE_MODELS:
        return None, None
    if spec.provider in {"openai", "anthropic"}:
        # Anthropic explicitly states that cache multipliers stack with Batch's 50% discount.
        def transform(rates: RateTable) -> RateTable:
            # A discount on an unpublished bucket is still unpublished.
            return {bucket: None if rate is None else rate / 2 for bucket, rate in rates.items()}

    elif spec.provider == "google" and model_id in _GOOGLE_STANDARD_CACHE_BATCH_MODELS:
        # Google's Batch tables discount input/output while cache hits remain at Standard rates.
        def transform(rates: RateTable) -> RateTable:
            input_rate = rates["input"]
            output_rate = rates["output"]
            return {
                "input": None if input_rate is None else input_rate / 2,
                "output": None if output_rate is None else output_rate / 2,
                "cached": rates["cached"],
                "cache_write": rates["cache_write"],
            }

    else:
        return None, None

    return transform(standard), transform(long_context) if long_context is not None else None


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


def get_default_reasoning_effort(model: str) -> str | None:
    """Return the catalog-owned default for a reasoning-capable model."""
    spec = get_model_spec(model)
    if spec is None or spec.reasoning is None or spec.reasoning.state not in {"supported", "mandatory"}:
        return None
    return spec.reasoning.default_effort


def get_supported_model_ids() -> list[str]:
    """Return provider-qualified model IDs (e.g., 'openai/gpt-4o')."""
    return [*_SUPPORTED_MODEL_ID_VALUES, *sorted(_extension_model_specs())]


def get_catalog_model_ids() -> list[str]:
    """Return live-catalog discovered model IDs, excluding the static allowlist."""
    return list(_CATALOG_REGISTRY.keys())


def get_known_model_ids() -> list[str]:
    """Return every exact model id the process can price and describe."""
    return [*get_supported_model_ids(), *get_catalog_model_ids()]


def get_model_category(model: str) -> ModelCategory:
    """Return the runtime and display category for an exact model ID."""
    normalized = model.split("/", 1)[-1].lower()
    if "embedding" in normalized or normalized.startswith("embed-") or "-embed-" in normalized:
        return "embedding"
    if "rerank" in normalized:
        return "rerank"
    return "chat"


def get_agentflow_model_catalog_ids() -> list[str]:
    """Return the exact chat models AgentFlow can run for interactive agents.

    Provider catalogs may describe models that cannot satisfy AgentFlow's
    runtime contract. Keep that eligibility decision here so admin clients and
    the user-facing model picker consume the same catalog instead of
    re-implementing capability filters. Return no models until the live catalog
    has been applied so startup cannot expose an unverified static list.
    """
    if not _CATALOG_READY:
        return []
    eligible_ids = (model_id for model_id in get_known_model_ids() if is_agentflow_model_catalog_id(model_id))
    replaced_ids = _apply_platform_model_replacements(eligible_ids)
    return sort_model_ids_for_display(model_id for model_id in replaced_ids if is_agentflow_model_catalog_id(model_id))


def _apply_platform_model_replacements(model_ids: Iterable[str]) -> tuple[str, ...]:
    replacements = _platform_model_replacements()
    return tuple(dict.fromkeys(replacements.get(model_id, model_id) for model_id in model_ids))


def is_model_currently_available(model_id: str) -> bool:
    """Return whether an exact model ID is in the applied live catalog set."""
    canonical_model_id = get_canonical_model_id(model_id)
    return (
        _CATALOG_READY
        and is_provider_qualified_catalog_model_id(model_id)
        and (canonical_model_id is None or canonical_model_id == model_id)
        and (_CATALOG_AVAILABLE_MODEL_IDS is None or model_id in _CATALOG_AVAILABLE_MODEL_IDS)
    )


def is_agentflow_model_catalog_id(model_id: str) -> bool:
    """Return whether a model satisfies AgentFlow's interactive-agent contract."""
    spec = get_model_spec(model_id)
    return (
        is_model_currently_available(model_id)
        and get_model_category(model_id) == "chat"
        and spec is not None
        and spec.supports_tools is True
    )


def get_model_access_catalog_ids() -> list[str]:
    """Return visible chat models, including models not yet proven invocable."""
    if not _CATALOG_READY:
        return []
    eligible_ids = (
        model_id
        for model_id in get_known_model_ids()
        if is_model_currently_available(model_id) and get_model_category(model_id) == "chat"
    )
    replaced_ids = _apply_platform_model_replacements(eligible_ids)
    return sort_model_ids_for_display(
        model_id
        for model_id in replaced_ids
        if is_model_currently_available(model_id) and get_model_category(model_id) == "chat"
    )


def get_default_enabled_model_ids() -> tuple[str, ...]:
    """Return the immutable initial selection used for tenant provisioning."""
    return tuple(sort_model_ids_for_display(_apply_platform_model_replacements(DEFAULT_ENABLED_MODEL_IDS)))


def _release_date_sort_rank(released_at: str | None) -> int:
    if not released_at:
        return 0
    try:
        return int(released_at.replace("-", ""))
    except ValueError:
        return 0


def model_display_sort_key(model: str) -> tuple[int, int, int, str, str]:
    """Sort models for user-facing selectors: provider groups, then newest first."""
    provider = get_model_provider(model, default="unknown") or "unknown"
    spec = get_model_spec(model)
    category = get_model_category(model)
    release_rank = _release_date_sort_rank(spec.released_at if spec else None)
    display_name = spec.name if spec else model

    return (
        _PROVIDER_DISPLAY_ORDER_INDEX.get(provider, len(_PROVIDER_DISPLAY_ORDER)),
        _MODEL_CATEGORY_DISPLAY_ORDER.get(category, len(_MODEL_CATEGORY_DISPLAY_ORDER)),
        -release_rank,
        display_name.casefold(),
        model,
    )


def sort_model_ids_for_display(model_ids: Iterable[str]) -> list[str]:
    """Return model IDs in the deterministic order selectors should render."""
    return sorted(model_ids, key=model_display_sort_key)


def get_supported_model_ids_for_display() -> list[str]:
    """Return supported model IDs in selector display order."""
    return sort_model_ids_for_display(get_supported_model_ids())


def is_supported_model(model: object) -> bool:
    """True iff model is a non-empty canonical provider-qualified string."""
    if not isinstance(model, str):
        return False
    if not model or model != model.strip():
        return False
    if "/" not in model:
        return False
    return model in _code_model_specs()


def is_catalog_model(model: object) -> bool:
    """True iff model is a live-catalog discovered provider-qualified string."""
    if not isinstance(model, str):
        return False
    if not _CATALOG_READY or not model or model != model.strip():
        return False
    if "/" not in model:
        return False
    return model in _CATALOG_REGISTRY


def get_canonical_model_id(model: str) -> str | None:
    """Return the canonical provider-qualified ID for registered model aliases.

    This is a narrow registry lookup, not permissive model normalization:
    unknown provider IDs and unsupported snapshot dates return ``None``.
    """
    if model in _CANONICAL_REGISTRY:
        return model
    if model in _extension_model_specs():
        return model
    alias = _MODEL_ID_ALIASES.get(model)
    if alias is not None:
        return alias
    if model in _CATALOG_REGISTRY:
        return model
    return None


def get_model_id_aliases(canonical_model_id: str) -> tuple[str, ...]:
    """Return registered lookup aliases that resolve to a canonical model ID."""
    return tuple(alias for alias, target in _MODEL_ID_ALIASES.items() if target == canonical_model_id)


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

    if not model:
        raise ValueError(
            f"Unsupported {field_name} '{model}'. Supported models: {', '.join(get_supported_model_ids())}"
        )
    if model != model.strip():
        raise ValueError(f"{field_name} cannot include leading or trailing whitespace.")
    if is_supported_model(model) or is_catalog_model(model):
        return model

    raise ValueError(f"Unsupported {field_name} '{model}'. Supported models: {', '.join(get_supported_model_ids())}")


def _validate_supported_model_id_for_schema(model: object) -> str:
    normalized = normalize_supported_model_id(model, allow_none=False)
    if normalized is None:
        raise ValueError("model is required")
    return normalized


def _add_supported_model_id_json_schema(schema: dict[str, Any]) -> None:
    schema["enum"] = get_supported_model_ids()


SupportedModelId: TypeAlias = Annotated[
    str,
    BeforeValidator(_validate_supported_model_id_for_schema),
    Field(json_schema_extra=_add_supported_model_id_json_schema),
]


def _validate_llm_config_values(config: Mapping[str, Any], field_name: str) -> None:
    if "model" in config:
        normalize_supported_model_id(
            config["model"],
            field_name=f"{field_name}.model",
            allow_none=False,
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
        if (
            response_format["type"] == "json_schema"
            and isinstance(model, str)
            and not supports_json_schema_response_format(model)
        ):
            raise ValueError(f"{field_name}.model '{model}' does not support strict JSON Schema response_format")


def build_llm_config(
    config: object,
    *,
    field_name: str = "llm_config",
    defaults: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a newly authored LLM config, omitting optional null values."""
    if not isinstance(config, dict):
        raise ValueError(f"{field_name} must be an object")

    unknown_keys = sorted((set(defaults or {}) | set(config)) - LLM_CONFIG_KEYS)
    if unknown_keys:
        raise ValueError(f"{field_name} contains unsupported keys: {', '.join(unknown_keys)}")
    if "model" in config and config["model"] is None:
        raise ValueError(f"{field_name}.model is required and must be one of: {', '.join(get_supported_model_ids())}")

    merged = {**dict(defaults or {}), **{key: value for key, value in config.items() if value is not None}}
    _validate_llm_config_values(merged, field_name)
    if merged.get("top_p") is not None and isinstance(merged.get("model"), str):
        validate_top_p_capability(merged["model"], field_name=field_name)
    return merged


def validate_llm_config_update(
    update: dict[str, Any],
    *,
    field_name: str = "llm_config",
) -> dict[str, Any]:
    """Validate a partial update without rewriting its patch semantics."""
    unknown_keys = sorted(set(update) - LLM_CONFIG_KEYS)
    if unknown_keys:
        raise ValueError(f"{field_name} contains unsupported keys: {', '.join(unknown_keys)}")
    if "model" in update and update["model"] is None:
        raise ValueError(f"{field_name}.model is required and must be one of: {', '.join(get_supported_model_ids())}")

    _validate_llm_config_values(
        {key: value for key, value in update.items() if value is not None},
        field_name,
    )
    if update.get("top_p") is not None and "model" in update:
        validate_top_p_capability(update.get("model"), field_name=field_name)
    return update


def apply_llm_config_update(
    current: Mapping[str, Any],
    update: Mapping[str, Any],
    *,
    defaults: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Apply a partial LLM-config update; null removes an optional setting."""
    patch = validate_llm_config_update(dict(update))
    merged = dict(current)
    # MIGRATION BOUNDARY (finite, ends when no stored llm_config carries
    # ``reasoning_effort``): a config persisted before the canonical
    # ``reasoning`` field existed still holds the legacy key. A patch supplying
    # ``reasoning`` is the client rewriting exactly that setting, so the legacy
    # key it supersedes is dropped here rather than colliding with it in
    # build_llm_config — which would make such a config permanently unpatchable.
    # Every other path still rejects both keys together.
    if patch.get("reasoning") is not None:
        merged.pop("reasoning_effort", None)
    for key, value in patch.items():
        if value is None:
            merged.pop(key, None)
        else:
            merged[key] = value
    return build_llm_config(merged, defaults=defaults)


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


def supports_vision(model: str) -> bool:
    """Check if a model supports vision/image input via the model registry."""
    spec = get_model_spec(model)
    return spec.supports_vision if spec else False


def supports_tools(model: str) -> bool:
    """Check if a model supports native function/tool calling."""
    spec = get_model_spec(model)
    return spec.supports_tools is True if spec else False


def supports_json_schema_response_format(model: str) -> bool:
    """Check if a model supports strict JSON-schema response_format."""
    spec = get_model_spec(model)
    return spec.supports_json_schema_response_format if spec else False


def validate_json_schema_model_id(model: str) -> str:
    """Reject a registered model that cannot produce strict JSON Schema."""
    if not supports_json_schema_response_format(model):
        raise ValueError(f"Model {model!r} must support strict JSON Schema responses")
    return model


JsonSchemaModelId: TypeAlias = Annotated[SupportedModelId, AfterValidator(validate_json_schema_model_id)]


def supports_top_p(model: str) -> bool:
    """Check whether a model accepts an explicit Top P override."""
    spec = get_model_spec(model)
    return spec.supports_top_p if spec else False


def validate_top_p_capability(model: str | None, *, field_name: str = "llm_config") -> None:
    """Reject a newly authored Top P override without proven model support."""
    if not isinstance(model, str) or not supports_top_p(model):
        raise ValueError(f"{field_name}.model {model!r} does not support Top P overrides")


def get_model_context_window(model: str) -> int | None:
    """Get the context window size for a given model.

    Delegates to get_model_spec for lookup; returns None if model not found.
    """
    spec = get_model_spec(model)
    return spec.context_window if spec else None


def public_rate_table(rates: RateTable | None) -> dict[str, float | None] | None:
    """Project a ``ModelSpec`` rate table onto the legacy numeric API payload.

    Every bucket a rate table declares is sent, including the ones whose rate is
    ``None``. Dropping those keys would collapse "this model or route publishes
    no rate for that operation" — the signal billing prices at a flagged ceiling
    — into "the payload did not mention it", which a client cannot tell apart
    from an older response shape.

    ``None`` in, ``None`` out: a model with no rate table at all is a different
    statement from a table whose buckets are unpublished.

    Rates narrow to ``float`` here because this is the historical numeric field.
    Clients that need the published rate exactly read the sibling
    ``*_exact`` string field, which :func:`serialize_rate_table` produces
    without going through binary floating point.
    """
    if rates is None:
        return None
    return {bucket: None if rate is None else float(rate) for bucket, rate in rates.items()}


def get_model_spec(model: str) -> ModelSpec | None:
    """
    Get the full model specification for a canonical model ID or lookup alias.

    Args:
        model: Model identifier

    Returns:
        ModelSpec object or None if model not found
    """
    # Resolve canonical/bare/snapshot-alias forms to the canonical id, then
    # serve the catalog override when one is installed for that model.
    canonical_model = get_canonical_model_id(model)
    if canonical_model is None:
        return None
    override = _SPEC_OVERRIDES.get(canonical_model)
    if override is not None:
        return override
    discovered = _CATALOG_REGISTRY.get(canonical_model)
    if discovered is not None:
        return discovered
    return _code_model_specs()[canonical_model]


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


class LLMGenerationConfig(BaseModel):
    """Validated generation knobs for framework-owned LLM operations."""

    model_config = ConfigDict(extra="forbid", strict=True)

    model: SupportedModelId | None = None
    temperature: float | None = None
    max_tokens: int | None = None
    reasoning: ReasoningConfig | None = None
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
        return build_llm_config(value)

    @model_validator(mode="after")
    def validate_model_capabilities(self) -> Self:
        if self.model is None:
            return self

        spec = get_model_spec(self.model)
        if spec is None:
            raise ValueError(f"llm_config.model '{self.model}' has no ModelSpec")
        if self.reasoning is not None and self.reasoning_effort is not None:
            raise ValueError("llm_config.reasoning and legacy reasoning_effort cannot both be supplied")
        reasoning_config = self.reasoning or ReasoningConfig.from_legacy(self.reasoning_effort)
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
        effective_effort = reasoning_config.effort
        thinking_enabled = effective_effort is not None and spec.thinking_mechanism is not None
        if thinking_enabled and spec.thinking_mechanism == "budget" and self.max_tokens is not None:
            assert effective_effort is not None
            budget_tokens = _REASONING_BUDGET_TOKENS[effective_effort]
            if self.max_tokens <= budget_tokens:
                raise ValueError(
                    f"llm_config.max_tokens must exceed reasoning budget {budget_tokens} for model '{self.model}'"
                )
        return self


def map_text_verbosity_for_model(verbosity: str | None, model: str) -> str | None:
    """
    Validate provider-native text verbosity against model capabilities.

    Returns the verbosity if supported, None if the model does not expose a
    native text verbosity parameter, or raises ValueError when the caller
    supplied an invalid option for a supporting model.
    """
    if verbosity is None:
        return None

    if verbosity not in TEXT_VERBOSITY_VALUES:
        raise ValueError(f"verbosity='{verbosity}' is invalid. Supported values: {list(TEXT_VERBOSITY_VALUES)}")

    spec = get_model_spec(model)
    if spec and spec.supported_text_verbosity is not None:
        if verbosity in spec.supported_text_verbosity:
            return verbosity
        raise ValueError(
            f"verbosity='{verbosity}' is not supported by model '{model}'. "
            f"Supported values: {spec.supported_text_verbosity}"
        )

    # Unknown/unsupported model — prompt fallback still applies, but don't send
    # a provider-native parameter that may fail strict APIs.
    return None
