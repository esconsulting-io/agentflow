"""Reasoning intent: validation against a model's capabilities, defaults, and provider encoding."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal, Self, TypeAlias

from pydantic import BaseModel, ConfigDict, Field, model_validator

from framework.llm.model_registry import (
    REASONING_EFFORT_ORDER,
    REASONING_EFFORT_RANK,
    REASONING_EFFORT_VALUES,
    ModelSpec,
    ReasoningCapabilities,
    ReasoningEffortValue,
    get_model_spec,
)
from framework.llm.provider_ids import OPENROUTER_PROVIDER_ID
from framework.logging.enhanced_logger import get_logger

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
    def from_legacy(cls, reasoning_effort: str | None) -> "ReasoningConfig":
        if reasoning_effort is None:
            return cls()
        if reasoning_effort not in REASONING_EFFORT_VALUES:
            supported = ", ".join(sorted(REASONING_EFFORT_VALUES))
            raise ValueError(f"reasoning_effort must be one of: {supported}")
        if reasoning_effort == "none":
            return cls(mode="disabled")
        return cls(mode="effort", effort=reasoning_effort)


def configured_llm_reasoning(llm_config: Mapping[str, Any]) -> ReasoningConfig | None:
    """The reasoning intent an agent's ``llm_config`` selects, or ``None`` for the model default.

    ``llm_config`` may carry ``reasoning`` (a :class:`ReasoningConfig` or its
    payload) or the legacy ``reasoning_effort`` key, never both.
    """
    configured = llm_config.get("reasoning")
    legacy_effort = llm_config.get("reasoning_effort")
    if configured is not None and legacy_effort is not None:
        raise ValueError("llm_config.reasoning and legacy reasoning_effort cannot both be supplied")
    if configured is not None:
        return configured if isinstance(configured, ReasoningConfig) else ReasoningConfig.model_validate(configured)
    if legacy_effort is not None:
        return ReasoningConfig.from_legacy(legacy_effort)
    return None


def reasoning_effort_as_reasoning(values: Mapping[str, Any]) -> dict[str, Any]:
    """``values`` (an ``llm_config``, a patch of one, or runtime overrides) without ``reasoning_effort``.

    A ``reasoning_effort`` value becomes the equivalent ``reasoning`` payload; a null one is dropped.
    Values for both keys are rejected.
    """
    effort = values.get("reasoning_effort")
    canonical = {key: value for key, value in values.items() if key != "reasoning_effort"}
    if effort is None:
        return canonical
    if values.get("reasoning") is not None:
        raise ValueError("reasoning and legacy reasoning_effort cannot both be supplied")
    if not isinstance(effort, str):
        raise ValueError("reasoning_effort must be a string")
    canonical["reasoning"] = ReasoningConfig.from_legacy(effort).model_dump(mode="json", exclude_none=True)
    return canonical


def log_legacy_reasoning_effort(entry_point: str, *, principal_kind: str | None, fields: Sequence[str]) -> None:
    """Record one request or stored-config write that carried the legacy ``reasoning_effort`` input."""
    logger.warning(
        f"Legacy reasoning_effort received at {entry_point}; converted to reasoning",
        event="legacy_reasoning_effort",
        data={"entry_point": entry_point, "principal_kind": principal_kind, "fields": sorted(fields)},
    )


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
        return [effort for effort in REASONING_EFFORT_ORDER if effort != "none"]
    return [effort for effort in capabilities.supported_efforts if effort != "none"]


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
        return ReasoningConfig(mode="effort", effort=min(efforts, key=lambda e: REASONING_EFFORT_RANK[e]))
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
