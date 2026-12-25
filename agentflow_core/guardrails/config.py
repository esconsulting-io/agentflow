"""Validation for definition-owned guardrail configuration."""

from __future__ import annotations

from jsonschema import Draft202012Validator

from agentflow_core.guardrails.definition import GuardrailDefinition, empty_guardrail_config_schema


def validate_guardrail_config(definition: GuardrailDefinition | None, value: object) -> dict[str, object]:
    """Return ``value`` itself — not a copy — once it satisfies the schema.

    A real ``dict`` both ways: jsonschema's ``"object"`` type check is an
    ``isinstance(..., dict)`` and rejects other mappings. Callers that hand the
    result on to a shared consumer are the ones responsible for making it
    read-only; see ``framework/guardrails/execution.py``.
    """
    if not isinstance(value, dict):
        raise ValueError("config must be an object")

    schema = definition.config_schema if definition else empty_guardrail_config_schema()
    error = next(Draft202012Validator(schema).iter_errors(value), None)
    if error is not None:
        path = ".".join(str(segment) for segment in error.absolute_path)
        field = f"config.{path}" if path else "config"
        raise ValueError(f"{field}: {error.message}")
    return value
