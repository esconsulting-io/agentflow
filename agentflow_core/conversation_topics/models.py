"""Exact topic settings and model-result contracts."""

from datetime import datetime
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from agentflow_core.model_requests.response_formats import strict_json_schema

OTHER_ID = "other"
TopicText = Annotated[str, StringConstraints(strict=True, min_length=1, max_length=80, pattern=r"^\S(?:[\s\S]*\S)?$")]
Definition = Annotated[str, StringConstraints(strict=True, min_length=1, max_length=500, pattern=r"^\S(?:[\s\S]*\S)?$")]


class TopicWrite(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: TopicText
    description: Definition
    active: bool = Field(default=True, strict=True)
    color: Annotated[str, StringConstraints(strict=True, pattern=r"^#[0-9A-Fa-f]{6}$")] = "#4285F4"


class Topic(TopicWrite):
    id: str
    source: Literal["system", "admin", "model"]


class TopicSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool = Field(default=False, strict=True)
    allow_creation: bool = Field(default=True, strict=True)
    max_topics: int = Field(default=30, strict=True, ge=1, le=100)


class TopicIssue(BaseModel):
    conversation_id: str
    status: Literal["failed", "too_large", "dispatching"]
    error: str | None
    updated_at: datetime


class TopicProcessingStatus(BaseModel):
    activity_start_at: datetime
    last_run_at: datetime | None
    cycle_pending: bool
    run_expires_at: datetime | None
    last_error: str | None
    last_result: dict[str, int]
    status_counts: dict[str, int]
    issues: list[TopicIssue]


class TopicOverview(BaseModel):
    settings: TopicSettings
    topics: list[Topic]
    processing: TopicProcessingStatus


class NewTopic(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: TopicText
    description: Definition

    @model_validator(mode="after")
    def reject_reserved_name(self) -> "NewTopic":
        if self.name == "Other":
            raise ValueError("Other is reserved; select its existing topic ID.")
        return self


class Classification(BaseModel):
    model_config = ConfigDict(extra="forbid")
    existing_topic_ids: list[Annotated[str, Field(strict=True)]] = Field(max_length=3)
    new_topic: NewTopic | None

    @model_validator(mode="after")
    def validate_assignments(self) -> "Classification":
        ids = self.existing_topic_ids
        if len(set(ids)) != len(ids) or not 1 <= len(ids) + (self.new_topic is not None) <= 3:
            raise ValueError("Select one to three distinct topics.")
        if OTHER_ID in ids and (len(ids) != 1 or self.new_topic is not None):
            raise ValueError("Other must be the only assignment.")
        return self

    def validate_catalog(self, topics: list[Topic], settings: TopicSettings) -> None:
        active = {topic.id for topic in topics if topic.active}
        if not set(self.existing_topic_ids) <= active:
            raise ValueError("Classification references an unavailable topic.")
        can_create = settings.allow_creation and len(active) < settings.max_topics
        if self.new_topic is not None and not can_create:
            raise ValueError("Topic creation is unavailable.")
        if OTHER_ID in self.existing_topic_ids and can_create:
            raise ValueError("Create a topic when no existing topic fits.")


def classification_format(topics: list[Topic], settings: TopicSettings) -> dict:
    active = [topic for topic in topics if topic.active]
    can_create = settings.allow_creation and len(active) < settings.max_topics
    selectable = [topic for topic in active if not can_create or topic.id != OTHER_ID]
    catalog = "\n".join(f"{t.id}: {t.name} — {t.description}" for t in selectable)
    new_schema = (
        {
            "anyOf": [
                {"type": "null"},
                {
                    "type": "object",
                    "properties": {"name": {"type": "string"}, "description": {"type": "string"}},
                    "required": ["name", "description"],
                    "additionalProperties": False,
                },
            ]
        }
        if can_create
        else {"type": "null"}
    )
    return strict_json_schema(
        "conversation_topics",
        {
            "existing_topic_ids": {
                "type": "array",
                "maxItems": 3 if selectable else 0,
                "items": {"type": "string", **({"enum": [t.id for t in selectable]} if selectable else {})},
                "description": (
                    "Select relevant IDs from this catalog:\n" + catalog  # noqa: S608  # QRY-5[not-sql]: not SQL: JSON-schema description text
                    if selectable
                    else "No existing topics are available. Propose a new topic."
                ),
            },
            "new_topic": new_schema,
        },
        ["existing_topic_ids", "new_topic"],
    )
