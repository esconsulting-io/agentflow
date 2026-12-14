"""Canonical request-time prompt block contract, shared by chat and Lab proposals."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from framework.prompts.block_registry import default_prompt_block_message, default_prompt_block_mode
from framework.utils.prompt_validation import (
    validate_prompt_block_name,
    validate_prompt_block_placement,
    validate_prompt_mode,
    validate_prompt_tags,
)

PROMPT_BLOCK_BODY_MAX_CHARS = 64_000
PROMPT_BLOCK_NAME_MAX_CHARS = 128


class InlinePromptBlock(BaseModel):
    """Request-time prompt block body supplied by an SDK/client."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(max_length=PROMPT_BLOCK_NAME_MAX_CHARS)
    description: str | None = Field(default=None, max_length=512)
    message: Literal["system", "user"] | None = Field(
        default=None,
        description=(
            "Where the block is placed: 'system' adds it to the system prompt for the whole conversation; 'user' "
            "adds it to a user message. Omitted: follows scope ('conversation' -> system, 'turn' -> user)."
        ),
    )
    type: Literal["static"] = "static"
    mode: Literal["cached", "real_time"] | None = None
    scope: Literal["conversation", "turn"] | None = Field(
        default=None,
        description=(
            "How long the block applies: 'conversation' for every turn, 'turn' for the current turn only. A 'turn' "
            "block must use message 'user'. Omitted: follows message ('system' -> conversation, 'user' -> turn), "
            "else 'turn'."
        ),
    )
    tags: list[str] = Field(default_factory=list)
    order: int | None = None
    ttl: int | None = Field(default=None, ge=1, le=3600)
    body: str = Field(..., max_length=PROMPT_BLOCK_BODY_MAX_CHARS)
    enabled: bool = True

    @field_validator("name")
    @classmethod
    def validate_name(cls, value: str) -> str:
        return validate_prompt_block_name(value)

    @field_validator("tags")
    @classmethod
    def validate_tags(cls, value: list[str]) -> list[str]:
        return validate_prompt_tags(value)

    @field_validator("body")
    @classmethod
    def validate_body(cls, value: str) -> str:
        if not isinstance(value, str):
            raise ValueError("'body' must be a string")
        return value

    @model_validator(mode="after")
    def apply_prompt_block_defaults(self) -> "InlinePromptBlock":
        if self.scope is None:
            self.scope = "conversation" if self.message == "system" else "turn"
        if self.message is None:
            self.message = default_prompt_block_message(self.scope)
        validate_prompt_block_placement(scope=self.scope, message=self.message, block_name=self.name)
        self.mode = validate_prompt_mode(self.mode, default=default_prompt_block_mode(self.scope))
        return self
