"""Shared persisted content and materializer result for a saved attachment."""

from pydantic import BaseModel, ConfigDict, Field, StrictInt, StrictStr


class SavedFileResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    file_id: StrictStr = Field(min_length=1, description="Saved attachment ID.")
    name: StrictStr = Field(min_length=1, description="Display filename.")
    size: StrictInt = Field(ge=0, description="File size in bytes.")
    content_type: StrictStr = Field(min_length=1, description="MIME type of the saved file.")
