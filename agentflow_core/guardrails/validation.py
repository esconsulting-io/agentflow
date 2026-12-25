"""Validators and ``Annotated`` types for the editable guardrail settings.

The service validates each submitted setting once with these functions, and the API request models declare the same
rules through the ``Annotated`` types, so both layers share one source per rule and limit.
"""

from __future__ import annotations

from typing import Annotated, cast

from pydantic import AfterValidator, Field

from agentflow_core.guardrails.definition import (
    GUARDRAIL_CADENCES,
    GUARDRAIL_VIOLATION_ACTIONS,
    GuardrailCadence,
    GuardrailStage,
    GuardrailViolationAction,
)
from agentflow_core.utils.validation import is_unpadded_str

GUARDRAIL_POLICY_MAX_LENGTH = 8000
GUARDRAIL_REPLACEMENT_MESSAGE_MAX_LENGTH = 2000
GUARDRAIL_CHECK_EVERY_N_MESSAGES_MAX = 10000


class GuardrailInvalidError(ValueError):
    """A guardrail setting breaks a rule. It is a ``ValueError`` so request-model validators report it as such."""


def validate_guardrail_policy(value: object) -> str:
    if not isinstance(value, str):
        raise GuardrailInvalidError("policy must be a string")
    if not value.strip():
        raise GuardrailInvalidError("policy cannot be empty")
    if len(value) > GUARDRAIL_POLICY_MAX_LENGTH:
        raise GuardrailInvalidError(f"policy cannot exceed {GUARDRAIL_POLICY_MAX_LENGTH} characters")
    return value


def validate_guardrail_replacement_message(value: object) -> str:
    if not isinstance(value, str):
        raise GuardrailInvalidError("replacement_message must be a string")
    if not value.strip():
        raise GuardrailInvalidError("replacement_message cannot be empty")
    if len(value) > GUARDRAIL_REPLACEMENT_MESSAGE_MAX_LENGTH:
        raise GuardrailInvalidError(
            f"replacement_message cannot exceed {GUARDRAIL_REPLACEMENT_MESSAGE_MAX_LENGTH} characters"
        )
    return value


def validate_guardrail_model_id(value: object) -> str:
    """A model id's shape; whether the tenant may run it is checked against its model policy."""
    if not isinstance(value, str):
        raise GuardrailInvalidError("model must be a string")
    if not value:
        raise GuardrailInvalidError("model must be a non-empty string")
    if not is_unpadded_str(value):
        raise GuardrailInvalidError("model cannot include leading or trailing whitespace")
    return value


def validate_guardrail_cadence(value: object) -> GuardrailCadence:
    if value not in GUARDRAIL_CADENCES:
        raise GuardrailInvalidError(f"cadence must be one of {sorted(GUARDRAIL_CADENCES)}")
    return cast(GuardrailCadence, value)


def validate_guardrail_check_every_n_messages(value: object) -> int:
    if type(value) is not int or not 1 <= value <= GUARDRAIL_CHECK_EVERY_N_MESSAGES_MAX:
        raise GuardrailInvalidError(
            f"check_every_n_messages must be an integer from 1 to {GUARDRAIL_CHECK_EVERY_N_MESSAGES_MAX}"
        )
    return value


def validate_guardrail_on_violation(value: object) -> GuardrailViolationAction:
    if value not in GUARDRAIL_VIOLATION_ACTIONS:
        raise GuardrailInvalidError(f"on_violation must be one of {sorted(GUARDRAIL_VIOLATION_ACTIONS)}")
    return cast(GuardrailViolationAction, value)


def validate_guardrail_on_violation_for_stage(
    action: GuardrailViolationAction, stage: GuardrailStage
) -> GuardrailViolationAction:
    """``replace`` ends the run with the replacement message, which only a response guardrail can do."""
    if action == "replace" and stage != "response":
        raise GuardrailInvalidError("Ending a run on violation is available only for response guardrails")
    return action


GuardrailPolicy = Annotated[str, AfterValidator(validate_guardrail_policy)]
GuardrailReplacementMessage = Annotated[str, AfterValidator(validate_guardrail_replacement_message)]
GuardrailModelId = Annotated[str, AfterValidator(validate_guardrail_model_id)]
GuardrailCheckEveryNMessages = Annotated[
    int, Field(strict=True), AfterValidator(validate_guardrail_check_every_n_messages)
]
