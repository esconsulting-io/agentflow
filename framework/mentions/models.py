from __future__ import annotations

from datetime import datetime
import re
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator

MENTION_KEY_PATTERN = r"^[a-z0-9_]+$"
MENTION_TRIGGER_MAX_CHARS = 4
_KEY_RE = re.compile(MENTION_KEY_PATTERN)


class MentionDefinition(BaseModel):
    """Tenant-facing mention type definition.

    ``provider_key`` selects a developer-authored adapter. Tenant admins can
    configure fields, display, drawer, and enrichment behavior, but they do
    not author arbitrary SQL, GraphQL, HTTP, or Python.
    """

    model_config = ConfigDict(extra="forbid")

    id: str
    key: str = Field(min_length=1, max_length=64, pattern=MENTION_KEY_PATTERN)
    label: str = Field(min_length=1, max_length=255)
    description: str = Field(default="", max_length=1024)
    trigger: str = Field(default="@", min_length=1, max_length=MENTION_TRIGGER_MAX_CHARS)
    icon: str = Field(default="alternate_email", max_length=100)
    icon_color: str = Field(default="gray", max_length=64)
    provider_key: str = Field(min_length=1, max_length=64, pattern=MENTION_KEY_PATTERN)
    source_config: dict[str, Any] = Field(default_factory=dict)
    display_config: dict[str, Any] = Field(default_factory=dict)
    drawer_config: dict[str, Any] = Field(default_factory=dict)
    enrichment_config: dict[str, Any] = Field(default_factory=dict)
    ref_config: dict[str, str] = Field(default_factory=dict)
    is_system: bool = False
    is_enabled: bool = True
    created_by_user_id: str | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None

    @field_validator("key", "provider_key")
    @classmethod
    def _normalize_key(cls, value: str) -> str:
        normalized = value.strip().lower()
        if not _KEY_RE.fullmatch(normalized):
            raise ValueError(f"must match {MENTION_KEY_PATTERN}")
        return normalized

    @field_validator("trigger")
    @classmethod
    def _normalize_trigger(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            raise ValueError("trigger cannot be empty")
        if any(ch.isspace() for ch in normalized):
            raise ValueError("trigger cannot contain whitespace")
        return normalized


class MentionOption(BaseModel):
    id: str
    name: str
    subtitle: str | None = None
    icon: str | None = None
    icon_color: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)


class MentionHydrationResult(BaseModel):
    id: str
    name: str
    fields: dict[str, Any] = Field(default_factory=dict)
    content: str | None = None
