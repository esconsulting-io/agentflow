"""Validation for definition-owned guardrail configuration."""

from __future__ import annotations

from jsonschema import Draft202012Validator

from framework.guardrails.definition import GuardrailDefinition


def validate_guardrail_config(definition: GuardrailDefinition, value: object) -> dict[str, object]:
    if not isinstance(value, dict):
        raise ValueError("config must be an object")
    error = next(Draft202012Validator(definition.config_schema).iter_errors(value), None)
    if error is not None:
        path = ".".join(str(segment) for segment in error.absolute_path)
        field = f"config.{path}" if path else "config"
        raise ValueError(f"{field}: {error.message}")
    return value
