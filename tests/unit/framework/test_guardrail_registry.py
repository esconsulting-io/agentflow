"""Registry-level tests for the guardrail definitions and built-ins."""

from __future__ import annotations

from typing import Any

import pytest

from framework.guardrails.constants import (
    ADHERENCE_GUARDRAIL_ID,
    GUARDRAIL_ALLOWED_MODELS,
    MAXIMUM_RESPONSE_LENGTH_GUARDRAIL_ID,
    PII_GUARDRAIL_ID,
    PROMPT_INJECTION_GUARDRAIL_ID,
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
        "stage": "prompt",
        "execution_mode": "background",
        "evaluator_type": "llm",
        "default_policy": "Flag anything suspicious.",
        "default_model": _ALLOWED[0],
        "allowed_models": _ALLOWED,
        "default_replacement_message": "Blocked by the test guardrail.",
        "cadence": "every_turn",
        "assigned_by_default": True,
    }
    kwargs.update(overrides)
    return GuardrailDefinition(**kwargs)


def test_builtin_guardrails_registered_with_shipped_defaults() -> None:
    by_slug = {d.slug: d for d in load_guardrail_definitions()}

    assert set(by_slug) == {
        PII_GUARDRAIL_ID,
        ADHERENCE_GUARDRAIL_ID,
        ROOST_OPEN_SAFETY_GUARDRAIL_ID,
        MAXIMUM_RESPONSE_LENGTH_GUARDRAIL_ID,
        PROMPT_INJECTION_GUARDRAIL_ID,
    }

    # Cadence must reproduce the position-based enforcement selection:
    # pii runs every turn; roost + adherence run on the first user message only.
    assert by_slug[PII_GUARDRAIL_ID].cadence == "every_turn"
    assert by_slug[ADHERENCE_GUARDRAIL_ID].cadence == "first_message"
    assert by_slug[ROOST_OPEN_SAFETY_GUARDRAIL_ID].cadence == "first_message"

    for definition in (
        by_slug[PII_GUARDRAIL_ID],
        by_slug[ADHERENCE_GUARDRAIL_ID],
        by_slug[ROOST_OPEN_SAFETY_GUARDRAIL_ID],
    ):
        assert definition.assigned_by_default is True
        assert definition.stage == "prompt"
        assert definition.execution_mode == "background"
        assert definition.evaluator_type == "llm"
        assert definition.default_model in definition.allowed_models
        # Deterministic catalog id keyed on slug.
        assert definition.id == guardrail_id_for(definition.slug)

    assert by_slug[ROOST_OPEN_SAFETY_GUARDRAIL_ID].default_model == "openrouter/openai/gpt-oss-safeguard-20b"
    assert by_slug[PII_GUARDRAIL_ID].default_policy.strip()
    assert by_slug[ROOST_OPEN_SAFETY_GUARDRAIL_ID].default_policy.strip()

    maximum_length = by_slug[MAXIMUM_RESPONSE_LENGTH_GUARDRAIL_ID]
    assert maximum_length.stage == "response"
    assert maximum_length.execution_mode == "blocking"
    assert maximum_length.evaluator_type == "deterministic"
    assert maximum_length.default_policy is None
    assert maximum_length.default_model is None
    assert maximum_length.allowed_models == ()
    assert maximum_length.default_config == {"max_characters": 2000}
    assert maximum_length.config_schema == {
        "type": "object",
        "properties": {
            "max_characters": {
                "type": "integer",
                "minimum": 1,
                "title": "Maximum characters",
                "description": "Counted as Unicode code points in the completed response.",
            }
        },
        "required": ["max_characters"],
        "additionalProperties": False,
    }
    assert maximum_length.assigned_by_default is False

    prompt_injection = by_slug[PROMPT_INJECTION_GUARDRAIL_ID]
    assert prompt_injection.stage == "prompt"
    assert prompt_injection.execution_mode == "blocking"
    assert prompt_injection.evaluator_type == "deterministic"
    assert prompt_injection.default_policy is None
    assert prompt_injection.default_model is None
    assert prompt_injection.allowed_models == ()
    assert prompt_injection.default_config == {}
    assert prompt_injection.assigned_by_default is False
    assert prompt_injection.user_prompt_only is True


def test_pii_policy_distinguishes_authorized_retrieval_from_supplied_sensitive_material() -> None:
    pii = next(definition for definition in load_guardrail_definitions() if definition.slug == PII_GUARDRAIL_ID)
    policy = pii.default_policy

    assert policy is not None
    assert "authenticated user's authorized mailbox, CRM, meetings, tasks, documents" in policy
    assert "full record content" in policy
    assert "email subject lines" in policy
    assert "data that the agent is asked to retrieve" in policy
    assert "credentials, API keys, passwords, private keys, government identifiers" in policy
    assert "private health or financial records" in policy
    assert "bypass access controls" in policy
    assert "downstream tools and services enforce the actual access boundary" in policy
    assert "protected sensitive material or seek data outside your authorized access" in pii.default_replacement_message
    assert "limit the request to data you're authorized to access" in pii.default_replacement_message


def test_definition_rejects_default_model_outside_allowed() -> None:
    with pytest.raises(ValueError, match="must be in allowed_models"):
        _definition("bad_model", default_model="openai/not-allowed")


def test_llm_definition_requires_policy_and_model() -> None:
    with pytest.raises(ValueError, match="requires a default policy"):
        _definition("missing_policy", default_policy=None)
    with pytest.raises(ValueError, match="requires a default model"):
        _definition("missing_model", default_model=None)


def test_deterministic_definition_rejects_llm_configuration() -> None:
    with pytest.raises(ValueError, match="cannot declare LLM configuration"):
        _definition(
            "deterministic_with_model",
            evaluator_type="deterministic",
            default_policy=None,
            default_model=None,
            allowed_models=_ALLOWED,
        )


def test_deterministic_definition_requires_evaluator() -> None:
    with pytest.raises(ValueError, match="requires a deterministic evaluator"):
        _definition(
            "missing_evaluator",
            evaluator_type="deterministic",
            default_policy=None,
            default_model=None,
            allowed_models=(),
        )


def test_definition_rejects_unknown_cadence() -> None:
    with pytest.raises(ValueError, match="cadence"):
        _definition("bad_cadence", cadence="hourly")


def test_registry_rejects_a_default_config_that_violates_its_schema() -> None:
    registry = GuardrailRegistry()
    with pytest.raises(ValueError, match="Additional properties are not allowed"):
        registry.register(_definition("bad_default", default_config={"unexpected": True}))


@pytest.mark.parametrize(
    "schema",
    [
        {
            "type": "object",
            "properties": {"enabled": {"type": "boolean"}},
            "required": [],
            "additionalProperties": False,
        },
        {
            "type": "object",
            "properties": {"nested": {"type": "object", "properties": {}}},
            "required": [],
            "additionalProperties": False,
        },
    ],
)
def test_definition_rejects_config_schema_the_settings_ui_cannot_render(schema: dict[str, object]) -> None:
    with pytest.raises(ValueError, match="config field"):
        _definition("unsupported_config_schema", config_schema=schema)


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
