"""Every framework-owned LLM helper call must pin its reasoning intent explicitly.

There is deliberately no global reasoning default any more: reasoning is decided
per request and validated against the effective model. That makes an unpinned
helper call site silently inherit whatever the provider defaults to, which moves
its cost and latency budget without anyone changing a line of that helper.

This is a source sweep rather than a runtime assertion because the regression it
guards is "someone adds a new call site and forgets" — no runtime test covers a
call site that does not exist yet.
"""

from __future__ import annotations

import ast
import dataclasses
from pathlib import Path

import pytest

from framework.llm.model_registry import (
    ReasoningConfig,
    ReasoningNotSupportedError,
    background_reasoning_for_model,
    get_code_model_spec,
    resolve_reasoning,
)

pytestmark = [pytest.mark.unit, pytest.mark.fast]

_REPO_ROOT = Path(__file__).resolve().parents[3]
_SCANNED_PACKAGES = ("app", "framework", "tools")
_DISPATCH_METHODS = {"create_chat_completion", "create_response"}

# The only call sites that legitimately carry no explicit reasoning kwarg: each
# forwards an already-decided intent rather than originating one.
_FORWARDING_CALL_SITES = {
    # The agent chat path forwards the caller's own ReasoningConfig via **kwargs.
    "framework/agents/agent.py",
    # create_response falls back to create_chat_completion for non-chainable
    # providers, forwarding the reasoning it already resolved.
    "framework/llm/litellm_service.py",
    # The guardrail helper builds its kwargs dict (including the pin) first.
    "framework/guardrails/prompt_guardrails.py",
}


def _dispatch_call_sites() -> list[tuple[str, int, bool]]:
    sites: list[tuple[str, int, bool]] = []
    for package in _SCANNED_PACKAGES:
        for path in sorted((_REPO_ROOT / package).rglob("*.py")):
            tree = ast.parse(path.read_text())
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                func = node.func
                name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", None)
                if name not in _DISPATCH_METHODS:
                    continue
                keywords = {keyword.arg for keyword in node.keywords}
                pinned = "reasoning" in keywords or None in keywords
                sites.append((str(path.relative_to(_REPO_ROOT)), node.lineno, pinned))
    return sites


def test_every_llm_dispatch_call_site_pins_reasoning_explicitly() -> None:
    sites = _dispatch_call_sites()
    assert len(sites) > 30, "the sweep found suspiciously few call sites — did the scan break?"

    unpinned = [
        f"{relpath}:{lineno}"
        for relpath, lineno, pinned in sites
        if not pinned and relpath not in _FORWARDING_CALL_SITES
    ]
    assert unpinned == [], (
        "These LLM call sites do not pin a reasoning intent and will inherit the "
        "provider default. Pass reasoning=background_reasoning_for_model(<model>) "
        f"for background helpers, or add a documented forwarding exemption: {unpinned}"
    )


@pytest.mark.parametrize(
    ("model", "expected"),
    [
        # Normal reasoning model that supports "low".
        ("openai/gpt-5.4-mini", ReasoningConfig(mode="effort", effort="low")),
        # Budget-thinking models: "low" is a 1024-token budget that cannot fit
        # under a helper's small max_tokens, so background work turns it off.
        ("anthropic/claude-sonnet-4-5-20250929", ReasoningConfig(mode="disabled")),
        ("anthropic/claude-haiku-4-5-20251001", ReasoningConfig(mode="disabled")),
        # Floor above low: raised to the model's lowest selectable effort rather
        # than rejected, which is what the deleted global default did.
        ("openai/gpt-5.5-pro", ReasoningConfig(mode="effort", effort="medium")),
        # No reasoning controls at all: send nothing, never a hard rejection.
        ("bedrock/anthropic.claude-3-5-haiku-20241022-v1:0", ReasoningConfig()),
        ("xai/grok-3", ReasoningConfig()),
    ],
)
def test_background_reasoning_reproduces_the_deleted_global_default(model: str, expected: ReasoningConfig) -> None:
    assert background_reasoning_for_model(model) == expected


def test_background_reasoning_pin_is_accepted_by_every_code_owned_model() -> None:
    """The pin must never turn a helper call into a dispatch rejection."""
    from framework.llm import model_registry

    rejected: list[str] = []
    for model_id, spec in model_registry._code_model_specs().items():
        try:
            resolve_reasoning(background_reasoning_for_model(model_id), spec)
        except ReasoningNotSupportedError as exc:
            rejected.append(f"{model_id}: {exc}")
    assert rejected == []


def test_background_reasoning_pin_never_buys_a_thinking_budget() -> None:
    """A thinking budget must fit under max_tokens; helper caps (titles: 100) do not.

    Dispatch raises ``max_tokens=100 must exceed reasoning budget 1024`` whenever
    a budget-thinking model resolves to an effort, so the pin must resolve to none.
    """
    from framework.llm import model_registry

    budget_models = {
        model_id: spec
        for model_id, spec in model_registry._code_model_specs().items()
        if spec.thinking_mechanism == "budget"
    }
    assert budget_models, "the sweep found no budget-thinking models — did the catalog change?"

    thinking = [
        model_id
        for model_id, spec in budget_models.items()
        if resolve_reasoning(background_reasoning_for_model(model_id), spec).effective_effort is not None
    ]
    assert thinking == []


def test_no_spec_declares_reasoning_through_the_retired_legacy_field() -> None:
    """The legacy ``supported_reasoning_efforts`` declaration is gone for good.

    Every spec now declares ``reasoning=ReasoningCapabilities(...)`` outright, so
    there is no derivation step between what a literal says and what the runtime
    resolves. ModelSpec itself rejects the retired keyword (it is no longer a
    field), and this pins that no source reintroduces it.
    """
    from framework.llm.model_registry import ModelSpec

    assert "supported_reasoning_efforts" not in {field.name for field in dataclasses.fields(ModelSpec)}

    with pytest.raises(TypeError, match="supported_reasoning_efforts"):
        ModelSpec(
            name="Legacy",
            context_window=1000,
            provider="openai",
            supported_reasoning_efforts=["low", "high"],  # type: ignore[call-arg]
            released_at="2026-08-24",
        )


def test_public_capability_payload_carries_no_inert_fields() -> None:
    """The payload is a public contract; every key must have a consumer.

    ``mandatory`` was redundant with ``state == "mandatory"``, and
    ``default_enabled`` / ``source_presence`` had zero readers. Trimmed before
    any client bound to them.
    """
    from framework.llm.model_registry import reasoning_capability_payload

    payload = reasoning_capability_payload(get_code_model_spec("anthropic/claude-opus-5").reasoning)

    assert payload is not None
    assert set(payload) == {
        "state",
        "effort_support",
        "supported_efforts",
        "supports_max_tokens",
        "default_effort",
        "provider_default_effort",
        "supports_enabled",
        "supports_disabled",
    }
    assert reasoning_capability_payload(None) is None


def test_background_reasoning_pin_is_the_cheapest_the_model_will_take() -> None:
    """Background helpers must not accidentally buy more thinking than 'low'."""
    spec = get_code_model_spec("openai/gpt-5.4-mini")
    decision = resolve_reasoning(background_reasoning_for_model("openai/gpt-5.4-mini"), spec)
    assert decision.effective_effort == "low"
