"""Reasoning intent: validation against a model's capabilities, defaults, and provider encoding."""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal, Self, TypeAlias

from pydantic import BaseModel, ConfigDict, Field, model_validator

from agentflow_core.artifacts.json_contract import canonical_json_hash
from agentflow_core.llm.model_registry import (
    REASONING_EFFORT_ORDER,
    REASONING_EFFORT_RANK,
    REASONING_EFFORT_VALUES,
    ModelSpec,
    ReasoningCapabilities,
    ReasoningEffortValue,
    get_model_spec,
    is_reasoning_effort,
)
from agentflow_core.model_requests.message_metadata import NATIVE_COMPACTION_KEY, REASONING_PROVENANCE_KEY
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.provider_catalog.provider_ids import OPENROUTER_PROVIDER_ID

logger = get_logger()


class ReasoningNotSupportedError(ValueError):
    """A reasoning control the effective model cannot honour.

    Every reasoning rejection — capability resolution and the dispatch-time
    clamp alike — raises this so the chat error classifier can present it as an
    actionable model-policy problem instead of an opaque ``internal_error``.
    The message is user-facing: name the model and the supported alternative.
    """


class ReasoningBudgetTooLargeError(ReasoningNotSupportedError):
    """The requested reasoning budget leaves no room for answer tokens."""


ReasoningMode: TypeAlias = Literal["omitted", "enabled", "disabled", "effort", "budget"]
REASONING_BUDGET_TOKENS = {"minimal": 1024, "low": 1024, "medium": 2048, "high": 4096, "xhigh": 8192, "max": 16384}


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
    def from_effort(cls, effort: str | None) -> "ReasoningConfig":
        """The config that selects one flat effort value: ``"none"`` disables reasoning, ``None`` keeps the default."""
        if effort is None:
            return cls()
        if not is_reasoning_effort(effort):
            supported = ", ".join(sorted(REASONING_EFFORT_VALUES))
            raise ValueError(f"reasoning effort must be one of: {supported}")
        if effort == "none":
            return cls(mode="disabled")
        return cls(mode="effort", effort=effort)


def configured_llm_reasoning(llm_config: Mapping[str, Any]) -> ReasoningConfig | None:
    """The reasoning intent an agent's ``llm_config`` selects, or ``None`` for the model default.

    ``llm_config`` carries it as ``reasoning``: a :class:`ReasoningConfig` or its payload.
    """
    configured = llm_config.get("reasoning")
    if configured is None:
        return None
    return configured if isinstance(configured, ReasoningConfig) else ReasoningConfig.model_validate(configured)


def agent_turn_reasoning(llm_config: Mapping[str, Any], model: str) -> ReasoningConfig:
    """The reasoning intent an agent turn sends when its request carries none.

    The agent's configured intent wins. Without one, the turn uses the effective
    model's catalog ``default_effort`` -- the same value every client renders as
    the agent's default -- through ``mode="enabled"``, so a model inherited from a
    parent run override resolves its own default. Models that publish no default
    effort keep ``omitted`` (provider default). An explicitly stored
    ``mode="omitted"`` still means provider default.

    A default is never allowed to produce a request the provider rejects: on a
    budget-thinking model whose ``max_tokens`` cannot exceed the default
    effort's thinking budget, the turn sends no reasoning and logs why.
    ``max_tokens`` is never raised to make room.
    """
    configured = configured_llm_reasoning(llm_config)
    if configured is not None:
        return configured
    spec = get_model_spec(model)
    capabilities = getattr(spec, "reasoning", None) if spec is not None else None
    if (
        spec is None
        or capabilities is None
        or capabilities.state not in {"supported", "mandatory"}
        or not capabilities.supports_enabled
        or capabilities.default_effort is None
    ):
        return ReasoningConfig()
    max_tokens = llm_config.get("max_tokens")
    thinking_budget = REASONING_BUDGET_TOKENS.get(capabilities.default_effort)
    if (
        spec.thinking_mechanism == "budget"
        and isinstance(max_tokens, int)
        and thinking_budget is not None
        and max_tokens <= thinking_budget
    ):
        logger.warning(
            f"Agent turn on '{model}' sends no reasoning: max_tokens={max_tokens} cannot exceed the "
            f"{thinking_budget}-token thinking budget of the default effort '{capabilities.default_effort}'",
            event="llm.default_reasoning_skipped",
            data={
                "model": model,
                "reason": "max_tokens_below_thinking_budget",
                "max_tokens": max_tokens,
                "default_effort": capabilities.default_effort,
                "thinking_budget_tokens": thinking_budget,
            },
        )
        return ReasoningConfig()
    return ReasoningConfig(mode="enabled")


def reasoning_in_use(config: ReasoningConfig, model: str) -> ReasoningConfig:
    """``config`` as the effort ``model`` thinks at: its catalog default when enabled, the provider's when omitted.

    An intent the catalog names no effort for, such as disabled, stays as it is.
    """
    spec = get_model_spec(model)
    if spec is None or spec.reasoning is None or config.mode not in {"enabled", "omitted"}:
        return config
    effort = spec.reasoning.default_effort if config.mode == "enabled" else spec.reasoning.provider_default_effort
    return config if effort is None else ReasoningConfig.from_effort(effort)


@dataclass(frozen=True)
class ReasoningDecision:
    """Runtime-only semantic result; provider IDs and wire evidence stay elsewhere."""

    config: ReasoningConfig
    reason: str
    effective_effort: str | None = None

    @property
    def dispatch_effort(self) -> str | None:
        """The reviewed effort wire value; unsupported disable intents stay omitted."""
        return "none" if self.reason == "disabled" else self.effective_effort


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
        if capabilities.effort_support in {"allowlist", "all"} and capabilities.default_effort is None:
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
        return [effort for effort in REASONING_EFFORT_ORDER if effort != "none"]
    return [effort for effort in capabilities.supported_efforts if effort != "none"]


def accepted_reasoning_efforts(spec: ModelSpec | None) -> list[ReasoningEffortValue]:
    """The flat effort values ``ReasoningConfig.from_effort`` turns into an intent ``resolve_reasoning`` accepts for
    ``spec``, in effort order; ``"none"`` (reasoning off) is listed when the model can stop reasoning."""
    accepted: list[ReasoningEffortValue] = []
    for effort in REASONING_EFFORT_ORDER:
        try:
            resolve_reasoning(ReasoningConfig.from_effort(effort), spec)
        except ReasoningNotSupportedError:
            continue
        accepted.append(effort)
    return accepted


REASONING_BUDGET_LABEL_PREFIX = "budget:"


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
        return f"{REASONING_BUDGET_LABEL_PREFIX}{config.reasoning_budget_tokens}"
    if config.mode == "disabled":
        return "none"
    if config.mode == "enabled":
        return "enabled"
    return "default"


def supported_reasoning_efforts_payload(capabilities: ReasoningCapabilities | None) -> list[str] | None:
    """The effort picker one client should render for these capabilities.

    ``allowlist`` models publish exactly what they declared, including ``"none"``
    where they can be turned off; clients map ``"none"`` to ``mode="disabled"``.

    ``all`` models (OpenRouter routes whose upstream declares no restriction)
    publish the full effort enum, with ``"none"`` included on the same condition
    an allowlist model would carry it: the model can actually stop reasoning.
    Models without an effort selector publish ``null``.
    """
    if capabilities is None or capabilities.effort_support in {"none", "unknown"}:
        return None
    if capabilities.effort_support == "allowlist":
        return list(capabilities.supported_efforts)
    return [effort for effort in REASONING_EFFORT_ORDER if effort != "none" or capabilities.supports_disabled]


BACKGROUND_REASONING_EFFORT: ReasoningEffortValue = "low"


def background_reasoning_for_model(model: str) -> ReasoningConfig:
    """The pinned reasoning intent for framework-owned background helper calls.

    Summaries, titles, guardrails, KB enrichment, query rewriting, vision
    captions and the rest are background work: they want the cheapest thinking
    that still answers, and they must never inherit whatever the chat path
    happens to default to — a default change would silently move their cost and
    latency budget.

    The pin is ``"low"``, raised to the model's floor when its lowest selectable
    effort is above low, and omitted entirely for models with no reasoning
    controls. A bare ``effort="low"`` would turn every helper model without
    reasoning controls into a hard rejection.

    The pin is computed against the model the caller names. If tenant model
    policy later remaps the request to a model that cannot honour it, the
    dispatch boundary rejects it loudly rather than quietly changing the intent.

    Budget-thinking models are the exception to ``"low"``: there the effort is a
    1024-token extended-thinking budget that must fit under ``max_tokens``, and
    helper calls routinely cap output far below that (titles at 100, query
    rewriting at 300). Pinning ``"low"`` rejects those calls at dispatch, so
    background work turns thinking off on budget models that can stop reasoning.
    """
    spec = get_model_spec(model)
    capabilities = getattr(spec, "reasoning", None)
    if (
        spec is not None
        and spec.thinking_mechanism == "budget"
        and capabilities is not None
        and capabilities.state == "supported"
        and capabilities.supports_disabled
    ):
        return ReasoningConfig(mode="disabled")
    efforts = request_reasoning_efforts(capabilities)
    if not efforts:
        return ReasoningConfig()
    if BACKGROUND_REASONING_EFFORT in efforts:
        return ReasoningConfig(mode="effort", effort=BACKGROUND_REASONING_EFFORT)
    floor = min(efforts, key=lambda effort: REASONING_EFFORT_RANK[effort])
    if REASONING_EFFORT_RANK[BACKGROUND_REASONING_EFFORT] < REASONING_EFFORT_RANK[floor]:
        return ReasoningConfig(mode="effort", effort=floor)
    raise ReasoningNotSupportedError(
        f"Model '{model}' does not support background reasoning effort "
        f"'{BACKGROUND_REASONING_EFFORT}'; supported values: {efforts}"
    )


def cheapest_supported_reasoning(spec: ModelSpec | None, *, prefer_effort: bool = False) -> ReasoningConfig:
    """The cheapest reasoning intent ``spec`` actually accepts.

    Callers that only want to warm a connection or a prompt cache want the
    least thinking the model will agree to. ``mode="disabled"`` is cheapest but
    is a hard error on models that cannot stop reasoning, so fall back to the
    lowest supported effort, then to ``mode="omitted"`` (send no reasoning
    control at all) for models that expose no selector. With ``prefer_effort``,
    select the lowest nonzero effort even when reasoning can be disabled.
    """
    capabilities = getattr(spec, "reasoning", None) if spec is not None else None
    if capabilities is None or capabilities.state in {"unsupported", "unknown"}:
        return ReasoningConfig(mode="disabled")
    efforts = request_reasoning_efforts(capabilities)
    if efforts and (prefer_effort or not capabilities.supports_disabled):
        return ReasoningConfig(mode="effort", effort=min(efforts, key=lambda e: REASONING_EFFORT_RANK[e]))
    if capabilities.supports_disabled:
        return ReasoningConfig(mode="disabled")
    return ReasoningConfig(mode="omitted")


def encode_openrouter_reasoning(decision: ReasoningDecision, spec: ModelSpec) -> dict[str, Any]:
    """Encode an already-validated decision for OpenRouter Chat Completions."""
    if spec.provider != "openrouter":
        raise ValueError(f"OpenRouter reasoning encoding received non-OpenRouter model '{spec.name}'")
    if decision.config.mode == "omitted":
        return {}
    if decision.config.mode == "enabled":
        return {"effort": decision.effective_effort} if decision.effective_effort is not None else {"enabled": True}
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


@dataclass(frozen=True)
class ReasoningReplayScope:
    """The model, provider account and tool set of one request, as the reasoning-artifact fence sees it."""

    model: str
    provider_account: str | None
    tools_digest: str


def reasoning_tools_digest(tools: list[dict[str, Any]] | None) -> str:
    """Digest of the tool set a request carries, recorded with the reasoning it produces."""
    return canonical_json_hash(tools or [], coerce_unserializable=True)


def reasoning_provenance(
    *, model: str, provider_account: str | None, tools: list[dict[str, Any]] | None
) -> dict[str, str | None]:
    """The model, provider account and tool set a response's reasoning artifacts are bound to."""
    return {"model": model, "account": provider_account, "tools_digest": reasoning_tools_digest(tools)}


def reasoning_artifacts_replay_to(
    message: dict[str, Any], *, target_model: str, provider_account: str | None, tools_digest: str | None
) -> bool:
    """Whether ``message``'s reasoning artifacts may be sent to ``target_model`` on ``provider_account``.

    Artifacts replay verbatim only to the model and provider account that produced them: encrypted
    items and signatures fail to decrypt or are dropped anywhere else. A model whose provider rejects
    earlier reasoning produced under a different tool set receives none produced under another one.
    """
    provenance = message.get(REASONING_PROVENANCE_KEY)
    if (
        not isinstance(provenance, dict)
        or provenance.get("model") != target_model
        or provenance.get("account") != provider_account
    ):
        return False
    spec = get_model_spec(target_model)
    if spec is None or spec.reasoning_artifact == "none":
        return False
    return not (spec.rejects_prefix_change and provenance.get("tools_digest") != tools_digest)


def native_compaction_replays_to(message: dict[str, Any], *, target_model: str, provider_account: str | None) -> bool:
    """Whether ``message``'s compaction items may stand in for the history they replaced, for ``target_model``.

    Compaction items are opaque provider state: only the model and provider account that produced them read them.
    """
    record = message.get(NATIVE_COMPACTION_KEY)
    if not isinstance(record, dict):
        return False
    provenance = record["provenance"]
    spec = get_model_spec(target_model)
    return (
        spec is not None
        and spec.native_compaction != "none"
        and provenance.get("model") == target_model
        and provenance.get("account") == provider_account
    )
