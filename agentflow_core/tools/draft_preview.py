"""Closed receipts for explicit, isolated tool-draft sample execution."""

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field


class ToolDraftPreviewReceipt(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal["tool_draft_preview"] = "tool_draft_preview"
    output_authority: Literal["untrusted_sample_output"] = "untrusted_sample_output"
    content_hash: str = Field(pattern=r"^[a-f0-9]{64}$")
    request_id: UUID
    draft_id: str
    actor_user_id: str
    permission_review_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    request_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    status: Literal["running", "succeeded", "failed", "interrupted", "superseded"]
    started_at: datetime
    completed_at: datetime | None = None
    timeout_seconds: int = Field(ge=1, le=10)
    network_enabled: Literal[False] = False
    integration_credentials_enabled: Literal[False] = False
    arguments_preview: str = Field(max_length=4096)
    result_preview: str | None = Field(default=None, max_length=8192)
    error: str | None = Field(default=None, max_length=2048)
