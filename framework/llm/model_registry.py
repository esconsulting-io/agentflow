"""Model specifications: the ``ModelSpec`` type, the checked-in catalog loader, model lookup and capability queries."""

from collections.abc import Iterable
from dataclasses import dataclass, field, fields
from datetime import date
from decimal import Decimal, InvalidOperation
from hashlib import sha256
import json
from math import isfinite
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any, Literal, Mapping, TypeAlias, get_args

from pydantic import AfterValidator, BeforeValidator, Field, WithJsonSchema

from framework.llm.operation_catalog import OPERATION_PRICES
from framework.llm.provider_ids import OPENROUTER_PROVIDER_ID
from framework.llm.utils import PROVIDER_REQUIRED, RequiredProvider, extract_provider

if TYPE_CHECKING:
    from framework.extensions.model_pricing import ExtensionModelPricingProvenance

SamplingParameter: TypeAlias = Literal["temperature", "top_p", "frequency_penalty", "presence_penalty"]
SAMPLING_PARAMETER_NAMES: tuple[SamplingParameter, ...] = (
    "temperature",
    "top_p",
    "frequency_penalty",
    "presence_penalty",
)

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


class ResponsesAPIRequiredError(ValueError):
    """A model that cannot be sent through the Chat Completions API."""

    def __init__(self, model: str) -> None:
        self.model = model
        super().__init__(f"Model '{model}' must be called through the Responses API")


ReasoningEffortValue: TypeAlias = Literal["none", "minimal", "low", "medium", "high", "xhigh", "max"]
ReasoningCapabilityState: TypeAlias = Literal["unsupported", "unknown", "supported", "mandatory"]
ReasoningEffortSupport: TypeAlias = Literal["unknown", "none", "allowlist", "all"]
ModelCategory: TypeAlias = Literal["chat", "embedding", "rerank", "image_generation", "decision"]
# Which provider API a model's agent turns use.
ModelTransport: TypeAlias = Literal["responses", "chat_completions"]
# The opaque or verbatim form in which a model returns reasoning that must be
# sent back unchanged for the model to keep it: an encrypted Responses item
# (OpenAI, xAI), a signed thinking block (Anthropic Claude, direct or Bedrock),
# a thought signature on tool calls (Gemini), or plaintext reasoning text the
# provider requires on assistant tool-call turns (DeepSeek).
ReasoningArtifact: TypeAlias = Literal["none", "encrypted_item", "signed_block", "thought_signature", "plaintext"]
# Readable reasoning AgentFlow asks the route for: ``summary`` requests the
# provider's reasoning summary (Responses ``reasoning.summary``, Anthropic
# ``thinking.display``); ``full`` routes return raw reasoning text without a
# request control; ``none`` requests nothing.
ReasoningDisplay: TypeAlias = Literal["none", "summary", "full"]
# The provider-native compaction the model offers: ``responses_compact`` is the
# Responses API ``/responses/compact`` endpoint (OpenAI and xAI).
NativeCompaction: TypeAlias = Literal["none", "responses_compact", "anthropic_compact"]
REASONING_EFFORT_VALUES: frozenset[str] = frozenset(get_args(ReasoningEffortValue))
DEFAULT_REASONING_EFFORT = "low"
REASONING_EFFORT_ORDER: tuple[ReasoningEffortValue, ...] = get_args(ReasoningEffortValue)
REASONING_EFFORT_RANK: dict[str, int] = {
    "none": 0,
    "minimal": 1,
    "low": 2,
    "medium": 3,
    "high": 4,
    "xhigh": 5,
    "max": 6,
}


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
            else min(efforts, key=lambda candidate: REASONING_EFFORT_RANK[candidate])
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


@dataclass(frozen=True)
class ImageGenerationCapabilities:
    sizes: tuple[str, ...]
    qualities: tuple[str, ...]
    output_formats: tuple[str, ...]
    backgrounds: tuple[str, ...]
    aspect_ratios: tuple[str, ...]
    default_size: str
    default_quality: str | None
    image_output_cost_per_1k_tokens: str
    pricing_source: str

    def __post_init__(self) -> None:
        for name in ("sizes", "qualities", "output_formats", "backgrounds", "aspect_ratios"):
            values = getattr(self, name)
            if not isinstance(values, (list, tuple)) or any(type(value) is not str or not value for value in values):
                raise ValueError(f"Invalid image capability {name}")
            object.__setattr__(self, name, tuple(values))
        if self.default_size not in self.sizes or (
            self.default_quality is not None and self.default_quality not in self.qualities
        ):
            raise ValueError("Image defaults must be supported options")
        price = Decimal(self.image_output_cost_per_1k_tokens)
        if not price.is_finite() or price <= 0:
            raise ValueError("Image output price must be positive")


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
    # Provider-published maximum output tokens per request. An agent turn that
    # sets no ``max_tokens`` sends this value; ``None`` means the provider
    # publishes no limit and such a turn fails at request build.
    max_tokens: int | None = None
    # Temperature configuration (set min=max to enforce a fixed temperature)
    default_temperature: float = 0.0
    min_temperature: float = 0.0
    max_temperature: float = 2.0
    # Vision/image input support
    supports_vision: bool = False
    image_generation: ImageGenerationCapabilities | None = None
    # Native function/tool calling support. ``None`` means the provider has
    # not published capability metadata; it is distinct from explicit false.
    supports_tools: bool | None = False
    supports_json_object_response_format: bool = False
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
    # Some models, such as xAI multi-agent, are not valid Chat Completions
    # targets. Callers must use ``create_response`` for those models.
    requires_responses_api: bool = field(default=False, kw_only=True)
    transport: ModelTransport = field(default="chat_completions", kw_only=True)
    reasoning_artifact: ReasoningArtifact = field(default="none", kw_only=True)
    reasoning_display: ReasoningDisplay = field(default="none", kw_only=True)
    native_compaction: NativeCompaction = field(default="none", kw_only=True)
    # The provider rejects a request whose earlier reasoning was produced under
    # a different system prompt or tool set (Claude Fable 5.2 returns 400
    # "block is bound to a different conversation").
    rejects_prefix_change: bool = field(default=False, kw_only=True)
    # Explicit provider support for each configurable sampling parameter. An
    # empty set is fail-closed: missing or malformed catalog metadata cannot
    # turn an unproven provider parameter into an allowed request.
    supported_sampling_params: frozenset[SamplingParameter] = field(default_factory=frozenset, kw_only=True)
    # Some providers support Top P only in a restricted interval.
    top_p_min: float | None = field(default=None, kw_only=True)
    top_p_max: float | None = field(default=None, kw_only=True)
    top_p_max_inclusive: bool = field(default=True, kw_only=True)
    # ISO public release/snapshot date used for user-facing display order.
    released_at: str = field(kw_only=True)
    # Optional provenance of the entry's metadata, surfaced on admin model
    # options. Every checked-in catalog entry sets both to null.
    catalog_source: str | None = None
    catalog_discovered_at: str | None = None

    decision_question_types: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        self.decision_question_types = tuple(self.decision_question_types)
        if len(set(self.decision_question_types)) != len(self.decision_question_types) or set(
            self.decision_question_types
        ) - {"noul", "choice", "score"}:
            raise ValueError("Unsupported decision question types")
        try:
            release_date = date.fromisoformat(self.released_at) if isinstance(self.released_at, str) else None
        except ValueError:
            release_date = None
        if release_date is None or release_date.isoformat() != self.released_at:
            raise ValueError(f"Model {self.name!r} field 'released_at' must be an ISO date, got {self.released_at!r}")
        if isinstance(self.image_generation, dict):
            self.image_generation = ImageGenerationCapabilities(**self.image_generation)
        if self.image_generation is not None and (
            self.cost_per_1k_tokens is None or type(self.max_tokens) is not int or self.max_tokens <= 0
        ):
            raise ValueError("Image-generation models require token prices and an output limit")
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


# LiteLLM route prefixes that map to a different application provider key.
PROVIDER_ALIASES = {"gemini": "google"}


_CODE_CATALOG_PATH = Path(__file__).with_name("catalog") / "models.json"

_STATIC_MODEL_SPEC_FIELDS = frozenset(item.name for item in fields(ModelSpec))
_STATIC_REASONING_FIELDS = frozenset(item.name for item in fields(ReasoningCapabilities))
_STATIC_BOOLEAN_FIELDS = frozenset(
    {
        "supports_vision",
        "supports_json_object_response_format",
        "supports_json_schema_response_format",
        "supports_prompt_caching",
        "top_p_max_inclusive",
        "requires_responses_api",
        "rejects_prefix_change",
    }
)
_STATIC_NUMBER_FIELDS = frozenset({"default_temperature", "min_temperature", "max_temperature"})
_STATIC_NULLABLE_NUMBER_FIELDS = frozenset({"top_p_min", "top_p_max"})
_STATIC_NULLABLE_INTEGER_FIELDS = frozenset({"context_window", "long_context_token_threshold", "max_tokens"})
_STATIC_RATE_BUCKETS = frozenset({"input", "output", "cached", "cache_write"})
_STATIC_RATE_TABLE_FIELDS = (
    "cost_per_1k_tokens",
    "long_context_cost_per_1k_tokens",
)
_STATIC_SERVICE_TIER_RATE_TABLE_FIELDS = (
    "service_tier_cost_per_1k_tokens",
    "long_context_service_tier_cost_per_1k_tokens",
)


def _canonical_json_bytes(value: object) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def is_provider_qualified_catalog_model_id(model_id: object) -> bool:
    if not isinstance(model_id, str) or not model_id or model_id != model_id.strip():
        return False
    if any(char.isspace() for char in model_id):
        return False
    provider, separator, route_id = model_id.partition("/")
    if separator != "/" or not provider or not route_id:
        return False
    return provider[0].isalpha() and all(char.islower() or char.isdigit() or char in {"_", "-"} for char in provider)


def _validate_static_rate_table(
    model_id: str,
    field_name: str,
    rates: object,
    *,
    nullable: bool,
) -> None:
    if rates is None and nullable:
        return
    error_prefix = f"Static model catalog entry {model_id!r} has incomplete required pricing; {field_name}"
    if not isinstance(rates, dict) or set(rates) != _STATIC_RATE_BUCKETS:
        raise RuntimeError(f"{error_prefix} must contain exactly input, output, cached, and cache_write")
    for bucket in ("input", "output", "cached", "cache_write"):
        value = rates[bucket]
        if value is None:
            if bucket in {"input", "output"}:
                raise RuntimeError(f"{error_prefix} bucket {bucket!r} must be non-null")
            continue
        try:
            exact_rate(value)
        except ValueError as exc:
            raise RuntimeError(
                f"{error_prefix} bucket {bucket!r} must be a finite non-negative decimal or null"
            ) from exc


def _validate_static_service_tier_rate_tables(model_id: str, field_name: str, tables: object) -> None:
    if tables is None:
        return
    if not isinstance(tables, dict) or not tables:
        raise RuntimeError(
            f"Static model catalog entry {model_id!r} field {field_name!r} must be null or a non-empty object"
        )
    for tier, rates in tables.items():
        if not isinstance(tier, str) or not tier or tier != tier.strip():
            raise RuntimeError(
                f"Static model catalog entry {model_id!r} field {field_name!r} "
                "tier names must be non-empty trimmed strings"
            )
        _validate_static_rate_table(model_id, f"{field_name}.{tier}", rates, nullable=False)


def _validate_static_spec_payload(model_id: str, spec_payload: Mapping[str, Any]) -> None:
    """Require an explicit, typed JSON value for every ModelSpec field.

    Optional fields remain explicit as ``null`` or an empty list. That keeps a
    missing catalog fact from silently acquiring a dataclass default and makes
    new execution controls a deliberate catalog-schema change.
    """
    provided_fields = set(spec_payload)
    missing_fields = sorted(_STATIC_MODEL_SPEC_FIELDS - provided_fields)
    unknown_fields = sorted(provided_fields - _STATIC_MODEL_SPEC_FIELDS)
    if missing_fields or unknown_fields:
        details = []
        if missing_fields:
            details.append(f"missing ModelSpec fields: {', '.join(missing_fields)}")
        if unknown_fields:
            details.append(f"unknown ModelSpec fields: {', '.join(unknown_fields)}")
        raise RuntimeError(f"Static model catalog entry {model_id!r} has an incomplete spec: {'; '.join(details)}")

    for field_name in ("name", "provider"):
        value = spec_payload[field_name]
        if not isinstance(value, str) or not value or value != value.strip():
            raise RuntimeError(
                f"Static model catalog entry {model_id!r} field {field_name!r} must be a non-empty trimmed string"
            )
    if not isinstance(spec_payload["description"], str):
        raise RuntimeError(f"Static model catalog entry {model_id!r} field 'description' must be a string")
    for field_name in ("catalog_source", "catalog_discovered_at"):
        value = spec_payload[field_name]
        if value is not None and (not isinstance(value, str) or not value or value != value.strip()):
            raise RuntimeError(
                f"Static model catalog entry {model_id!r} field {field_name!r} "
                "must be a non-empty trimmed string or null"
            )
    for field_name in _STATIC_RATE_TABLE_FIELDS:
        _validate_static_rate_table(
            model_id,
            field_name,
            spec_payload[field_name],
            nullable=field_name != "cost_per_1k_tokens",
        )
    for field_name in _STATIC_SERVICE_TIER_RATE_TABLE_FIELDS:
        _validate_static_service_tier_rate_tables(model_id, field_name, spec_payload[field_name])

    reasoning = spec_payload["reasoning"]
    if not isinstance(reasoning, dict) or set(reasoning) != _STATIC_REASONING_FIELDS:
        raise RuntimeError(
            f"Static model catalog entry {model_id!r} must declare every reasoning capability field explicitly"
        )

    for field_name in _STATIC_BOOLEAN_FIELDS:
        if not isinstance(spec_payload[field_name], bool):
            raise RuntimeError(f"Static model catalog entry {model_id!r} field {field_name!r} must be a boolean")
    if spec_payload["supports_tools"] is not None and not isinstance(spec_payload["supports_tools"], bool):
        raise RuntimeError(f"Static model catalog entry {model_id!r} field 'supports_tools' must be a boolean or null")

    for field_name in _STATIC_NUMBER_FIELDS:
        value = spec_payload[field_name]
        if isinstance(value, bool) or not isinstance(value, int | float) or not isfinite(float(value)):
            raise RuntimeError(f"Static model catalog entry {model_id!r} field {field_name!r} must be a finite number")
    if not (spec_payload["min_temperature"] <= spec_payload["default_temperature"] <= spec_payload["max_temperature"]):
        raise RuntimeError(
            f"Static model catalog entry {model_id!r} temperature bounds must contain the default temperature"
        )
    for field_name in _STATIC_NULLABLE_NUMBER_FIELDS:
        value = spec_payload[field_name]
        if value is not None and (
            isinstance(value, bool) or not isinstance(value, int | float) or not isfinite(float(value))
        ):
            raise RuntimeError(f"Static model catalog entry {model_id!r} field {field_name!r} must be a number or null")
    for field_name in _STATIC_NULLABLE_INTEGER_FIELDS:
        value = spec_payload[field_name]
        if value is not None and (isinstance(value, bool) or not isinstance(value, int) or value <= 0):
            raise RuntimeError(
                f"Static model catalog entry {model_id!r} field {field_name!r} must be a positive integer or null"
            )

    for field_name in ("supported_sampling_params", "supported_prompt_cache_ttls", "decision_question_types"):
        value = spec_payload[field_name]
        if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
            raise RuntimeError(f"Static model catalog entry {model_id!r} field {field_name!r} must be a string list")
    text_verbosity = spec_payload["supported_text_verbosity"]
    if text_verbosity is not None and (
        not isinstance(text_verbosity, list) or any(not isinstance(item, str) for item in text_verbosity)
    ):
        raise RuntimeError(
            f"Static model catalog entry {model_id!r} field 'supported_text_verbosity' must be a string list or null"
        )
    if text_verbosity is not None and (
        len(set(text_verbosity)) != len(text_verbosity) or set(text_verbosity) - set(TEXT_VERBOSITY_VALUES)
    ):
        raise RuntimeError(
            f"Static model catalog entry {model_id!r} field 'supported_text_verbosity' contains unsupported values"
        )
    for field_name, allowed in (
        ("transport", get_args(ModelTransport)),
        ("reasoning_artifact", get_args(ReasoningArtifact)),
        ("reasoning_display", get_args(ReasoningDisplay)),
        ("native_compaction", get_args(NativeCompaction)),
    ):
        if spec_payload[field_name] not in allowed:
            raise RuntimeError(
                f"Static model catalog entry {model_id!r} field {field_name!r} must be one of {', '.join(allowed)}"
            )
    if spec_payload["requires_responses_api"] and spec_payload["transport"] != "responses":
        raise RuntimeError(f"Static model catalog entry {model_id!r} requires the Responses API transport")
    if spec_payload["thinking_mechanism"] not in {None, "budget", "adaptive"}:
        raise RuntimeError(
            f"Static model catalog entry {model_id!r} field 'thinking_mechanism' must be budget, adaptive, or null"
        )


def _load_static_code_catalog(path: Path = _CODE_CATALOG_PATH) -> tuple[dict[str, ModelSpec], dict[str, Any], str]:
    """Load the reviewed, code-owned candidate catalog without network or database I/O."""
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"Static model catalog could not be loaded from {path}") from exc
    if not isinstance(payload, dict) or payload.get("schema_version") != 1:
        raise RuntimeError("Static model catalog must use schema_version=1")
    raw_models = payload.get("models")
    if not isinstance(raw_models, dict) or not raw_models:
        raise RuntimeError("Static model catalog must contain a non-empty models object")

    source = payload.get("source")
    required_source_fields = {
        "name",
        "package",
        "git_revision",
        "source_url",
        "package_url",
        "package_sha256",
        "generated_module_sha256",
        "license",
        "license_sha256",
        "attribution_file",
    }
    if not isinstance(source, dict) or required_source_fields - set(source):
        raise RuntimeError("Static model catalog source provenance is incomplete")
    if not isinstance(payload.get("captured_at"), str) or not payload["captured_at"]:
        raise RuntimeError("Static model catalog captured_at is required")

    specs: dict[str, ModelSpec] = {}
    alias_owners: dict[str, str] = {}
    for model_id, entry in raw_models.items():
        if not is_provider_qualified_catalog_model_id(model_id):
            raise RuntimeError(f"Static model catalog contains invalid model id {model_id!r}")
        if not isinstance(entry, dict) or not isinstance(entry.get("upstream"), dict):
            raise RuntimeError(f"Static model catalog entry {model_id!r} has no upstream provenance")
        if not isinstance(entry.get("default_enabled"), bool):
            raise RuntimeError(f"Static model catalog entry {model_id!r} requires a boolean default_enabled")
        aliases = entry.get("aliases")
        if not isinstance(aliases, list) or not all(
            isinstance(alias, str) and alias and alias == alias.strip() for alias in aliases
        ):
            raise RuntimeError(f"Static model catalog entry {model_id!r} requires an aliases list of trimmed ids")
        for alias in aliases:
            if alias in raw_models or alias in alias_owners:
                raise RuntimeError(f"Static model catalog alias {alias!r} is not unique")
            alias_owners[alias] = model_id
        spec_payload = entry.get("spec")
        if not isinstance(spec_payload, dict):
            raise RuntimeError(f"Static model catalog entry {model_id!r} has no spec object")
        _validate_static_spec_payload(model_id, spec_payload)
        normalized = dict(spec_payload)
        if isinstance(normalized.get("supported_text_verbosity"), list):
            normalized["supported_text_verbosity"] = tuple(normalized["supported_text_verbosity"])
        try:
            specs[model_id] = ModelSpec(**normalized)
        except (TypeError, ValueError) as exc:
            raise RuntimeError(f"Static model catalog entry {model_id!r} is invalid: {exc}") from exc
    return specs, payload, sha256(_canonical_json_bytes(raw_models)).hexdigest()


_CANONICAL_REGISTRY, _CODE_CATALOG_METADATA, _CODE_CATALOG_DIGEST = _load_static_code_catalog()
# Initial selection for new tenants. Existing tenants keep their saved
# selection; adding a catalog entry does not grant access automatically.
_DEFAULT_ENABLED_MODEL_IDS: tuple[str, ...] = tuple(
    model_id for model_id, entry in _CODE_CATALOG_METADATA["models"].items() if entry["default_enabled"]
)

_EMBEDDING_MODEL_SPECS: dict[str, ModelSpec] = {
    "openai/text-embedding-3-small": ModelSpec(
        "Text Embedding 3 Small",
        8191,
        "openai",
        "OpenAI text embedding model",
        cost_per_1k_tokens={
            "input": OPERATION_PRICES["openai/text-embedding-3-small"].unit_price,
            "output": Decimal("0"),
            "cached": None,
            "cache_write": None,
        },
        released_at="2024-01-25",
    ),
    "openai/text-embedding-3-large": ModelSpec(
        "Text Embedding 3 Large",
        8191,
        "openai",
        "OpenAI text embedding model",
        cost_per_1k_tokens={
            "input": OPERATION_PRICES["openai/text-embedding-3-large"].unit_price,
            "output": Decimal("0"),
            "cached": None,
            "cache_write": None,
        },
        released_at="2024-01-25",
    ),
    "openai/text-embedding-ada-002": ModelSpec(
        "Text Embedding Ada 002",
        8191,
        "openai",
        "OpenAI text embedding model",
        cost_per_1k_tokens={
            "input": OPERATION_PRICES["openai/text-embedding-ada-002"].unit_price,
            "output": Decimal("0"),
            "cached": None,
            "cache_write": None,
        },
        released_at="2022-12-15",
    ),
    "bedrock/amazon.titan-embed-text-v2:0": ModelSpec(
        "Amazon Titan Text Embeddings V2",
        8192,
        "bedrock",
        "Amazon Bedrock text embedding model",
        cost_per_1k_tokens={
            "input": OPERATION_PRICES["bedrock/amazon.titan-embed-text-v2:0"].unit_price
            * Decimal("1000")
            / OPERATION_PRICES["bedrock/amazon.titan-embed-text-v2:0"].unit_size,
            "output": Decimal("0"),
            "cached": None,
            "cache_write": None,
        },
        released_at="2024-05-30",
    ),
    "openrouter/openai/text-embedding-3-small": ModelSpec(
        "Text Embedding 3 Small (OpenRouter)",
        8191,
        OPENROUTER_PROVIDER_ID,
        "OpenAI text embedding model routed through OpenRouter",
        released_at="2024-01-25",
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
        and spec.reasoning.effort_support in {"allowlist", "all"}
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


def _validate_vision_image_budgets(specs: Mapping[str, ModelSpec], *, source: str) -> None:
    """Require an image budget for every vision model's provider, so replayed images never exceed its limits."""
    from framework.vision.types import PROVIDER_IMAGE_BUDGETS

    unbudgeted = sorted(
        model_id
        for model_id, spec in specs.items()
        if spec.supports_vision and spec.provider not in PROVIDER_IMAGE_BUDGETS
    )
    if unbudgeted:
        raise RuntimeError(
            f"{source} declares vision models whose provider has no image budget in "
            f"framework.vision.types.PROVIDER_IMAGE_BUDGETS: {unbudgeted}"
        )


def validate_model_specs(specs: Mapping[str, ModelSpec], *, source: str) -> None:
    """Validate model-spec invariants shared by core and extension registries."""
    _validate_default_reasoning_effort_contract(specs, source=source)
    _validate_vision_image_budgets(specs, source=source)


validate_model_specs(_CANONICAL_REGISTRY, source="Code registry")


# Lookup aliases: the bare "model" id of a canonical "provider/model" id (the
# first catalog entry claiming a bare id owns it), plus each entry's aliases.
_MODEL_ID_ALIASES: dict[str, str] = {}
_bare_ids: set[str] = set()
for _key in _CANONICAL_REGISTRY:
    _bare = _key.split("/", 1)[1]
    if "/" not in _bare and _bare not in _bare_ids:
        _bare_ids.add(_bare)
        _MODEL_ID_ALIASES[_bare] = _key
    # Provider snapshot and friendly ids recorded on the catalog entry resolve
    # to the canonical id for lookup only; supported-model lists stay canonical.
    for _alias in _CODE_CATALOG_METADATA["models"][_key]["aliases"]:
        _MODEL_ID_ALIASES[_alias] = _key


def _extension_model_specs() -> dict[str, ModelSpec]:
    from framework.extensions.contributions import extension_contribution_registry

    return extension_contribution_registry.platform_model_specs()


def _platform_model_replacements() -> dict[str, str]:
    from framework.extensions.contributions import extension_contribution_registry

    return extension_contribution_registry.platform_model_replacements()


def get_extension_model_pricing_provenance(
    model_id: str,
) -> "ExtensionModelPricingProvenance | None":
    """Return explicit production ModelSpec pricing authority for an exact model ID."""
    from framework.extensions.contributions import extension_contribution_registry

    return extension_contribution_registry.production_model_pricing_for_model(model_id)


def _code_model_specs() -> dict[str, ModelSpec]:
    return {**_CANONICAL_REGISTRY, **_extension_model_specs()}


def get_code_catalog_digest() -> str:
    """Return the stable SHA-256 identity of normalized code-owned model definitions."""
    return _CODE_CATALOG_DIGEST


def get_code_catalog_metadata() -> Mapping[str, Any]:
    """Return non-secret provenance for the checked-in static catalog."""
    return {
        "catalog_id": _CODE_CATALOG_METADATA["catalog_id"],
        "captured_at": _CODE_CATALOG_METADATA["captured_at"],
        "content_sha256": _CODE_CATALOG_DIGEST,
        "source": dict(_CODE_CATALOG_METADATA["source"]),
    }


def get_code_model_spec(canonical_id: str) -> ModelSpec:
    """Return the code-owned spec (JSON catalog or extension) for a canonical id.

    Raises:
        KeyError: If ``canonical_id`` is not a canonical registry key.
    """
    return _code_model_specs()[canonical_id]


def get_model_provider(model: str, *, default: str | None | RequiredProvider = PROVIDER_REQUIRED) -> str | None:
    """Return the application/provider-key owner for a model.

    For most models this matches the LiteLLM prefix. Gemini is the exception:
    LiteLLM routes through ``gemini/...`` while tenant keys and provider config
    are stored as ``google``. A model with no registry entry and no provider
    prefix returns *default* when the caller names one, and raises
    ``ValueError`` otherwise.
    """
    spec = get_model_spec(model)
    if spec:
        return spec.provider
    provider = extract_provider(model, default=default)
    return PROVIDER_ALIASES.get(provider, provider) if provider else provider


def get_supported_model_ids() -> list[str]:
    """Return provider-qualified model IDs (e.g., 'openai/gpt-4o'); image models are listed separately."""
    return [
        model
        for model in [*_SUPPORTED_MODEL_ID_VALUES, *sorted(_extension_model_specs())]
        if get_model_category(model) not in {"image_generation", "decision"}
    ]


def get_supported_embedding_model_ids() -> tuple[str, ...]:
    """Keep curated order and append embedding IDs from late extension registrations."""
    extension_ids = [model for model in _extension_model_specs() if get_model_category(model) == "embedding"]
    return tuple(dict.fromkeys([*_EMBEDDING_MODEL_SPECS, *sort_model_ids_for_display(extension_ids)]))


def get_known_model_ids() -> list[str]:
    """Return every exact model id the process can price and describe."""
    return [*get_supported_model_ids(), *get_image_generation_model_ids(), *get_decision_model_ids()]


def get_model_category(model: str) -> ModelCategory:
    """Return the runtime and display category for an exact model ID."""
    spec = get_model_spec(model)
    if spec is not None and spec.decision_question_types:
        return "decision"
    if spec is not None and spec.image_generation is not None:
        return "image_generation"
    normalized = model.split("/", 1)[-1].lower()
    if (
        "embedding" in normalized
        or normalized.startswith("embed-")
        or "-embed-" in normalized
        or ".embed-" in normalized
    ):
        return "embedding"
    if "rerank" in normalized:
        return "rerank"
    return "chat"


def get_model_catalog_ids(*, agent_invocable: bool) -> list[str]:
    """Return the catalog's chat models in display order, after platform replacements.

    With ``agent_invocable`` the list holds only models that satisfy AgentFlow's
    interactive-agent contract (:func:`is_agentflow_model_catalog_id`), so admin
    clients and the user-facing model picker consume one eligibility decision.
    Without it the list holds every chat catalog candidate, including models not
    yet proven invocable. The filter applies both before and after replacement:
    a replacement target must itself be eligible. Static presence is only
    candidacy; tenant configuration, pricing scope, provider access, and exact
    Bedrock inventory remain independent dispatch gates.
    """

    def eligible(model_id: str) -> bool:
        if agent_invocable:
            return is_agentflow_model_catalog_id(model_id)
        return is_model_catalog_candidate(model_id) and get_model_category(model_id) == "chat"

    replaced_ids = _apply_platform_model_replacements(
        model_id for model_id in get_known_model_ids() if eligible(model_id)
    )
    return sort_model_ids_for_display(model_id for model_id in replaced_ids if eligible(model_id))


def _apply_platform_model_replacements(model_ids: Iterable[str]) -> tuple[str, ...]:
    replacements = _platform_model_replacements()
    return tuple(dict.fromkeys(replacements.get(model_id, model_id) for model_id in model_ids))


def is_model_catalog_candidate(model_id: str) -> bool:
    """Return whether an exact canonical ID is in the code catalog.

    This is deliberately tenant-independent. Callers must still intersect the
    candidate with tenant policy, credentials, pricing scope, and provider
    access before treating it as selectable or dispatchable.
    """
    return get_canonical_model_id(model_id) == model_id and model_id in _code_model_specs()


def is_agentflow_model_catalog_id(model_id: str) -> bool:
    """Return whether a model satisfies AgentFlow's interactive-agent contract."""
    spec = get_model_spec(model_id)
    return (
        is_model_catalog_candidate(model_id)
        and get_model_category(model_id) == "chat"
        and spec is not None
        and spec.supports_tools is True
    )


def get_default_enabled_model_ids() -> tuple[str, ...]:
    """Return the curated initial selection used for new-tenant provisioning."""
    return tuple(sort_model_ids_for_display(_apply_platform_model_replacements(_DEFAULT_ENABLED_MODEL_IDS)))


def _release_date_sort_rank(released_at: str | None) -> int:
    if released_at is None:
        return 0
    return date.fromisoformat(released_at).toordinal()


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


def is_supported_model(model: object) -> bool:
    """True iff model is a non-empty canonical provider-qualified string."""
    if not isinstance(model, str):
        return False
    if not model or model != model.strip():
        return False
    if "/" not in model:
        return False
    return model in _code_model_specs()


def get_canonical_model_id(model: str) -> str | None:
    """Return the canonical provider-qualified ID for registered model aliases.

    This is a narrow registry lookup, not permissive model normalization:
    unknown provider IDs and unsupported snapshot dates return ``None``.
    """
    if model in _CANONICAL_REGISTRY:
        return model
    from framework.extensions.contributions import extension_contribution_registry

    if extension_contribution_registry.platform_model_spec(model) is not None:
        return model
    return _MODEL_ID_ALIASES.get(model)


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
    if is_supported_model(model):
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


def supports_vision(model: str) -> bool:
    """Check if a model supports vision/image input via the model registry."""
    spec = get_model_spec(model)
    return spec.supports_vision if spec else False


def supports_tools(model: str) -> bool:
    """Check if a model supports native function/tool calling."""
    spec = get_model_spec(model)
    return spec.supports_tools is True if spec else False


def supports_json_object_response_format(model: str) -> bool:
    """Check declared support for unrestricted JSON-object responses."""
    spec = get_model_spec(model)
    return spec.supports_json_object_response_format if spec else False


def validate_model_response_format(model: str, response_format: Mapping[str, Any] | None) -> None:
    """Reject a response format the selected model cannot enforce."""
    if response_format is None:
        return
    if response_format["type"] == "json_object":
        supported, label = supports_json_object_response_format(model), "JSON object"
    elif response_format["type"] == "json_schema":
        supported, label = supports_json_schema_response_format(model), "strict JSON Schema"
    else:
        raise ValueError(f"Unsupported response format: {response_format['type']!r}")
    if not supported:
        raise ValueError(f"Model {model!r} does not support {label} responses")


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
# A ``JsonSchemaModelId`` whose JSON schema is a plain string. Tool arguments use it: validation is identical, and
# the schema an agent's model reads on every turn does not enumerate the catalog, which would also list models the
# tenant has not enabled.
JsonSchemaModelArgument: TypeAlias = Annotated[JsonSchemaModelId, WithJsonSchema({"type": "string"})]


def validate_image_generation_model_id(model: str) -> str:
    if model not in get_image_generation_model_ids():
        raise ValueError(f"Model {model!r} does not support image generation")
    return model


ImageGenerationModelId: TypeAlias = Annotated[str, AfterValidator(validate_image_generation_model_id)]


def get_image_generation_model_ids() -> tuple[str, ...]:
    return tuple(model for model, spec in _code_model_specs().items() if spec.image_generation is not None)


def supports_top_p(model: str) -> bool:
    """Check whether a model accepts an explicit Top P override."""
    spec = get_model_spec(model)
    return spec.supports_top_p if spec else False


def get_model_context_window(model: str) -> int | None:
    """Get the context window size for a given model.

    Delegates to get_model_spec for lookup; returns None if model not found.
    """
    spec = get_model_spec(model)
    return spec.context_window if spec else None


class ModelOutputLimitUnavailableError(ValueError):
    """The model catalog publishes no maximum output tokens for the requested model."""

    def __init__(self, model: str, message: str) -> None:
        super().__init__(message)
        self.model = model


def model_max_output_tokens(model: str) -> int:
    """Return the catalog's maximum output tokens for ``model``.

    Raises :class:`ModelOutputLimitUnavailableError` when the model is unknown
    or its catalog entry publishes no output limit, so a request without an
    explicit ``max_tokens`` is never sent with a guessed one.
    """
    spec = get_model_spec(model)
    if spec is None:
        raise ModelOutputLimitUnavailableError(
            model, f"Model {model!r} is not in the model catalog, so it has no maximum output tokens"
        )
    if spec.max_tokens is None:
        raise ModelOutputLimitUnavailableError(
            model,
            f"Model {model!r} has no catalog maximum output tokens; set max_tokens explicitly or add the "
            "provider-published limit to the model catalog",
        )
    return spec.max_tokens


def public_rate_table(rates: RateTable | None) -> dict[str, float | None] | None:
    """Project a ``ModelSpec`` rate table onto the numeric API payload.

    Every bucket a rate table declares is sent, including the ones whose rate is
    ``None``. Dropping those keys would collapse "this model or route publishes
    no rate for that operation" — the signal billing prices at a flagged ceiling
    — into "the payload did not mention it", which a client cannot tell apart
    from an older response shape.

    ``None`` in, ``None`` out: a model with no rate table at all is a different
    statement from a table whose buckets are unpublished.

    Rates narrow to ``float`` for this numeric field.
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
    embedding_spec = _EMBEDDING_MODEL_SPECS.get(model)
    if embedding_spec is not None:
        return embedding_spec
    # Resolve canonical/bare/snapshot-alias forms to the canonical id.
    canonical_model = get_canonical_model_id(model)
    if canonical_model is None:
        return None
    from framework.extensions.contributions import extension_contribution_registry

    contributed = extension_contribution_registry.platform_model_spec(canonical_model)
    if contributed is not None:
        return contributed
    return _CANONICAL_REGISTRY.get(canonical_model)


def normalize_temperature_for_model(model: str, temperature: float) -> float:
    """Clamp a requested temperature to the model's allowed range.

    A model whose minimum equals its maximum accepts exactly one temperature.
    A model without a registry spec receives the requested value unchanged.
    """
    spec = get_model_spec(model)
    if spec is None:
        return temperature
    return max(spec.min_temperature, min(spec.max_temperature, temperature))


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


def get_decision_model_ids() -> list[str]:
    """Reviewed models callable through the native decision operation."""
    return sort_model_ids_for_display(model for model in _code_model_specs() if get_model_category(model) == "decision")


def validate_decision_model_id(model: str) -> str:
    if model not in get_decision_model_ids():
        raise ValueError(f"Unsupported decision model {model!r}")
    return model
