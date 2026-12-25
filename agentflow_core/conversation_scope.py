"""Durable, server-recorded conversation creation scope and its public attribution."""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from agentflow_core.utils.validation import is_exact_str


class ConversationScopeSegment(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    provider: str
    scope_type: str
    scope_id: str
    display_name: str | None = None

    @field_validator("provider", "scope_type", "scope_id")
    @classmethod
    def exact_text(cls, value: str | None) -> str | None:
        if value is not None and not is_exact_str(value):
            raise ValueError("Scope values must be non-empty exact strings")
        return value

    @field_validator("display_name")
    @classmethod
    def nonblank_display_name(cls, value: str | None) -> str | None:
        if value is not None and not value.strip():
            raise ValueError("Scope display_name cannot be blank")
        return value


class ConversationCreationScope(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    version: Literal[1] = 1
    path: list[ConversationScopeSegment] = Field(min_length=1)

    @field_validator("version", mode="before")
    @classmethod
    def exact_version(cls, value: object) -> object:
        if type(value) is not int or value != 1:
            raise ValueError("Creation scope version must be 1")
        return value


class RecordedConversationCreationScope(ConversationCreationScope):
    status: Literal["recorded"] = "recorded"


class UnrecordedConversationCreationScope(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    status: Literal["partition_only", "unknown"]


ConversationCreationScopeAttribution = Annotated[
    RecordedConversationCreationScope | UnrecordedConversationCreationScope, Field(discriminator="status")
]


def creation_scope_attribution(
    scope: ConversationCreationScope | None, partition: str | None
) -> ConversationCreationScopeAttribution:
    if scope is not None:
        return RecordedConversationCreationScope(version=scope.version, path=scope.path)
    return UnrecordedConversationCreationScope(status="partition_only" if partition is not None else "unknown")
