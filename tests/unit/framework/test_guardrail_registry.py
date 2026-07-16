"""Registry-level tests for the guardrail definitions and the three built-ins."""

from __future__ import annotations

from typing import Any

import pytest

from framework.guardrails.constants import (
    ADHERENCE_GUARDRAIL_ID,
    GUARDRAIL_ALLOWED_MODELS,
    PII_GUARDRAIL_ID,
    ROOST_OPEN_SAFETY_GUARDRAIL_ID,
)
from framework.guardrails.definition import GuardrailDefinition, guardrail_id_for
from framework.guardrails.definitions import load_guardrail_definitions
from framework.registry import GuardrailRegistry

pytestmark = pytest.mark.unit

_ALLOWED = tuple(sorted(GUARDRAIL_ALLOWED_MODELS))


def _definition(slug: str, **overrides: Any) -> GuardrailDefinition:
    kwargs: dict[str, Any] = {
        "slug": slug,
        "label": "Custom probe",
        "description": "A test guardrail.",
        "guardrail_type": "policy_evaluator",
        "default_policy": "Flag anything suspicious.",
        "default_model": _ALLOWED[0],
        "allowed_models": _ALLOWED,
        "default_replacement_message": "Blocked by the test guardrail.",
        "cadence": "every_turn",
        "default_enabled": True,
    }
    kwargs.update(overrides)
    return GuardrailDefinition(**kwargs)


def test_three_builtin_guardrails_registered_with_shipped_defaults() -> None:
    by_slug = {d.slug: d for d in load_guardrail_definitions()}

    assert set(by_slug) == {PII_GUARDRAIL_ID, ADHERENCE_GUARDRAIL_ID, ROOST_OPEN_SAFETY_GUARDRAIL_ID}

    # Cadence must reproduce the position-based enforcement selection:
    # pii runs every turn; roost + adherence run on the first user message only.
    assert by_slug[PII_GUARDRAIL_ID].cadence == "every_turn"
    assert by_slug[ADHERENCE_GUARDRAIL_ID].cadence == "first_message"
    assert by_slug[ROOST_OPEN_SAFETY_GUARDRAIL_ID].cadence == "first_message"

    for definition in by_slug.values():
        assert definition.default_enabled is True
        assert definition.guardrail_type == "policy_evaluator"
        assert definition.default_model in definition.allowed_models
        # Deterministic catalog id keyed on slug.
        assert definition.id == guardrail_id_for(definition.slug)

    assert by_slug[ROOST_OPEN_SAFETY_GUARDRAIL_ID].default_model == "openrouter/openai/gpt-oss-safeguard-20b"
    assert by_slug[PII_GUARDRAIL_ID].default_policy.strip()
    assert by_slug[ROOST_OPEN_SAFETY_GUARDRAIL_ID].default_policy.strip()


def test_definition_rejects_default_model_outside_allowed() -> None:
    with pytest.raises(ValueError, match="must be in allowed_models"):
        _definition("bad_model", default_model="openai/not-allowed")


def test_definition_rejects_unknown_cadence() -> None:
    with pytest.raises(ValueError, match="cadence"):
        _definition("bad_cadence", cadence="hourly")


def test_registry_reregistration_is_idempotent() -> None:
    registry = GuardrailRegistry()
    definition = _definition("dup_slug")
    registry.register(definition)
    # Re-registering the identical definition is a no-op, not a conflict.
    registry.register(_definition("dup_slug"))
    assert registry.get("dup_slug") == definition


def test_registry_conflicting_same_slug_different_config_raises() -> None:
    registry = GuardrailRegistry()
    registry.register(_definition("dup_slug"))
    with pytest.raises(ValueError, match="Conflicting guardrail registration"):
        registry.register(_definition("dup_slug", default_policy="A different policy."))
