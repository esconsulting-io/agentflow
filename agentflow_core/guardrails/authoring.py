"""The shared creation contract for guardrail APIs and reviewable drafts."""

from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, model_validator

from agentflow_core.guardrails.definition import (
    GuardrailCadence,
    GuardrailExecutionMode,
    GuardrailStage,
    GuardrailViolationAction,
)
from agentflow_core.guardrails.validation import (
    GuardrailCheckEveryNMessages,
    GuardrailModelId,
    GuardrailPolicy,
    GuardrailReplacementMessage,
    validate_guardrail_on_violation_for_stage,
)


class GuardrailCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    name: Annotated[str, Field(min_length=1, max_length=255)]
    description: Annotated[str, Field(max_length=1024)] = ""
    stage: GuardrailStage
    execution_mode: GuardrailExecutionMode
    policy: GuardrailPolicy
    model: GuardrailModelId
    replacement_message: GuardrailReplacementMessage
    cadence: GuardrailCadence = "every_turn"
    check_every_n_messages: GuardrailCheckEveryNMessages = 1
    on_violation: GuardrailViolationAction = "correct"

    @model_validator(mode="after")
    def _on_violation_fits_stage(self) -> "GuardrailCreateRequest":
        validate_guardrail_on_violation_for_stage(self.on_violation, self.stage)
        return self
