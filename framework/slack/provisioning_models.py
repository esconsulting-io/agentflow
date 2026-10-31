"""Persisted provisioning state shared by Slack setup and safe settings projections."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

PROVISIONING_KEY = "provisioning"


class SlackProvisioningStatus(BaseModel):
    model_config = ConfigDict(extra="forbid")

    app_id: str | None = Field(default=None, pattern=r"^A[A-Z0-9]+$")
    stage: Literal["creating", "creation_unknown", "creation_failed", "created", "configured"]

    @model_validator(mode="after")
    def require_created_app_id(self):
        if (self.stage in {"created", "configured"}) != (self.app_id is not None):
            raise ValueError("Only a created Slack application must carry its app ID.")
        return self
