"""Wire contracts for temporary artifact viewer commands and receipts."""

from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, JsonValue, model_validator

from agentflow_core.artifacts.json_contract import canonical_json_bytes


class ViewTarget(BaseModel):
    model_config = ConfigDict(extra="forbid")
    artifact_id: str = Field(pattern=r"^art_[A-Za-z0-9_-]{1,128}$")
    kind: str = Field(pattern=r"^[A-Za-z][A-Za-z0-9_-]{0,127}$")
    component_id: str = Field(pattern=r"^[A-Za-z][A-Za-z0-9_-]{0,127}$")
    incarnation: UUID
    interaction_revision: int = Field(strict=True, ge=0)
    definition_hash: str = Field(pattern=r"^[a-f0-9]{64}$")
    current_view: dict[str, JsonValue] | None = None
    updated_at: str = Field(min_length=1, max_length=64)


class ViewRegistration(BaseModel):
    model_config = ConfigDict(extra="forbid")
    conversation_id: str = Field(min_length=1, max_length=132)
    targets: list[ViewTarget] = Field(max_length=32)

    @model_validator(mode="after")
    def unique_targets(self) -> "ViewRegistration":
        keys = {(target.artifact_id, target.component_id) for target in self.targets}
        if len(keys) != len(self.targets):
            raise ValueError("View target identities must be unique.")
        return self


class ViewCredential(BaseModel):
    model_config = ConfigDict(extra="forbid")
    viewer_id: UUID
    token: str


class ViewOutcome(BaseModel):
    model_config = ConfigDict(extra="forbid")
    status: Literal["applied", "unavailable", "superseded", "failed"]
    observed: dict[str, JsonValue] = Field(default_factory=dict, max_length=16)

    @model_validator(mode="after")
    def bounded_observation(self) -> "ViewOutcome":
        if len(canonical_json_bytes(self.observed)) > 16 * 1024:
            raise ValueError("Observed artifact view state exceeds 16 KiB.")
        return self


class ViewReceipt(BaseModel):
    model_config = ConfigDict(extra="forbid")
    viewer_id: UUID
    token: Annotated[str, Field(min_length=32, max_length=128)]
    outcome: ViewOutcome


class ArtifactViewCommand(ViewTarget):
    type: Literal["artifact_view_command"] = "artifact_view_command"
    command_id: UUID
    viewer_id: UUID
    conversation_id: str
    sequence: int = Field(strict=True, ge=1)
    operation: str
    arguments: dict[str, JsonValue]
    expires_at: float
