"""Exact prompt-chip contracts shared by agent settings and chat surfaces."""

from typing import Annotated, Literal, get_args

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator

from agentflow_core.icons.contracts import ICON_ASSET_ID_PATTERN
from agentflow_core.utils.validation import is_unpadded_str

PROMPT_CHIP_MAX_ITEMS = 8
PROMPT_CHIP_LABEL_MAX_LENGTH = 120
PROMPT_CHIP_PROMPT_MAX_LENGTH = 4_000
PROMPT_CHIP_TARGET_AGENT_NAME_MAX_LENGTH = 255

PromptChipSource = Literal["default", "agent_override"]
PromptChipIcon = Literal[
    "crew-lead",
    "crew-think",
    "crew-know",
    "crew-act",
    "crew-protect",
    "crew-measure",
    "crew-under-the-hood",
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

    icon: Annotated[
        str,
        StringConstraints(pattern=f"^({'|'.join(get_args(PromptChipIcon))}|{ICON_ASSET_ID_PATTERN})$", strict=True),
    ]
    label: str = Field(strict=True, min_length=1, max_length=PROMPT_CHIP_LABEL_MAX_LENGTH)
    prompt: str = Field(strict=True, min_length=1, max_length=PROMPT_CHIP_PROMPT_MAX_LENGTH)
    target_agent_name: str | None = Field(
        default=None,
        strict=True,
        min_length=1,
        max_length=PROMPT_CHIP_TARGET_AGENT_NAME_MAX_LENGTH,
    )

    @field_validator("label", "prompt", "target_agent_name")
    @classmethod
    def validate_exact_text(cls, value: str | None) -> str | None:
        if value is None:
            return value
        if not value.strip():
            raise ValueError("prompt chip values cannot be blank")
        if not is_unpadded_str(value):
            raise ValueError("prompt chip values cannot include leading or trailing whitespace")
        return value


DEFAULT_PROMPT_CHIPS: tuple[PromptChip, ...] = (
    PromptChip(
        icon="calendar",
        label="Upcoming meetings",
        prompt="Can you show me my upcoming meetings for the week?",
        target_agent_name="MeetingsAgent",
    ),
    PromptChip(
        icon="clipboard_document_check",
        label="Outstanding tasks",
        prompt="Which of my tasks are still outstanding?",
        target_agent_name="TasksAgent",
    ),
    PromptChip(
        icon="email",
        label="Recent Emails",
        prompt="Can you summarize my recent emails?",
        target_agent_name="EmailsAgent",
    ),
)


def effective_prompt_chips(prompt_chips: list[PromptChip] | None) -> list[PromptChip]:
    """Resolve an agent override without collapsing an explicit empty list."""

    return list(DEFAULT_PROMPT_CHIPS if prompt_chips is None else prompt_chips)


def prompt_chip_source(prompt_chips: list[PromptChip] | None) -> PromptChipSource:
    """Describe whether the effective chips came from defaults or an agent override."""

    return "default" if prompt_chips is None else "agent_override"
