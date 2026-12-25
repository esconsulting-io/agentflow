"""The saved base definition loaded by an agent, independently of invocation overrides."""

from pydantic import BaseModel, ConfigDict, Field


class SavedAgentDefinition(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    agent_id: str = Field(min_length=1)
    revision: int = Field(ge=1)
