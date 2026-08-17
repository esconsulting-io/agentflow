"""Exact prompt-chip contracts shared by agent settings and chat surfaces."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

PROMPT_CHIP_MAX_ITEMS = 8
PROMPT_CHIP_LABEL_MAX_LENGTH = 120
PROMPT_CHIP_PROMPT_MAX_LENGTH = 4_000

PromptChipSource = Literal["default", "agent_override"]
PromptChipIcon = Literal[
    "label",
    "label-3",
    "flag",
    "star_outline",
    "person",
    "group",
    "contacts",
    "event",
    "calendar",
    "clipboard_document_check",
    "clock",
    "email",
    "bolt",
    "filter",
    "keyword-tag",
    "database",
    "dashboard",
    "insights",
    "kpi",
    "book",
    "chat",
]


class PromptChip(BaseModel):
    """A welcome action with an icon and label whose prompt is submitted."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    icon: PromptChipIcon
    label: str = Field(strict=True, min_length=1, max_length=PROMPT_CHIP_LABEL_MAX_LENGTH)
    prompt: str = Field(strict=True, min_length=1, max_length=PROMPT_CHIP_PROMPT_MAX_LENGTH)

    @field_validator("label", "prompt")
    @classmethod
    def validate_exact_text(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("prompt chip values cannot be blank")
        if value != value.strip():
            raise ValueError("prompt chip values cannot include leading or trailing whitespace")
        return value


DEFAULT_PROMPT_CHIPS: tuple[PromptChip, ...] = (
    PromptChip(
        icon="calendar",
        label="Upcoming meetings",
        prompt="Can you show me my upcoming meetings for the week?",
    ),
    PromptChip(
        icon="clipboard_document_check",
        label="Outstanding tasks",
        prompt="Which of my tasks are still outstanding?",
    ),
    PromptChip(
        icon="email",
        label="Recent Emails",
        prompt="Can you summarize my recent emails?",
    ),
)


def effective_prompt_chips(prompt_chips: list[PromptChip] | None) -> list[PromptChip]:
    """Resolve an agent override without collapsing an explicit empty list."""

    return list(DEFAULT_PROMPT_CHIPS if prompt_chips is None else prompt_chips)


def prompt_chip_source(prompt_chips: list[PromptChip] | None) -> PromptChipSource:
    """Describe whether the effective chips came from defaults or an agent override."""

    return "default" if prompt_chips is None else "agent_override"
