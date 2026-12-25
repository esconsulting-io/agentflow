"""Shared, read-only visual inspection contract for artifact components."""

from typing import Annotated
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

INSPECT_OPERATION = "artifact.inspect"


class InspectArtifact(BaseModel):
    """See this component's pixels. Prefer original pixels for images; capture the current view for charts and maps."""

    model_config = ConfigDict(extra="forbid")


class InspectionObserved(BaseModel):
    model_config = ConfigDict(extra="forbid")
    file_id: UUID
    captured_at: AwareDatetime
    caption: Annotated[str, Field(strict=True, min_length=1, max_length=500)]


class VisualControls:
    state_model = InspectArtifact
    operations = {INSPECT_OPERATION: InspectArtifact}

    @staticmethod
    def arguments(_operation: str, values: dict, _component: dict) -> dict:
        return InspectArtifact.model_validate(values).model_dump(mode="json")

    @staticmethod
    def observed(_operation: str, _arguments: dict, values: dict) -> dict:
        return InspectionObserved.model_validate(values).model_dump(mode="json")
