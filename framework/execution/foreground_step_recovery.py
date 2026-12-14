"""Recovery record for an interrupted foreground step."""

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

StepPhase = Literal["prepared", "tool_dispatching", "tool_complete", "model_dispatching"]


class ForegroundStepRecovery(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    version: Literal[1] = 1
    phase: StepPhase
    issuer: dict[str, Any]
    claim_generation: int = Field(ge=1)
    # Every committed adoption is retained, even if its Redis CAS never ran.
    generations: list[int] = Field(min_length=2, max_length=4)

    @model_validator(mode="after")
    def validate_lineage(self):
        if (
            any(type(value) is not int or value < 1 for value in self.generations)
            or self.generations != sorted(set(self.generations))
            or self.issuer.get("generation") != self.generations[-1]
        ):
            raise ValueError("Foreground recovery requires its exact bounded root lineage")
        return self
