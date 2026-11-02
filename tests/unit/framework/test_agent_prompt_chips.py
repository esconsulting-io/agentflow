from __future__ import annotations

from types import SimpleNamespace

from pydantic import ValidationError
import pytest

from framework.database.agent_mapping import agent_model_to_config
from framework.database.migration_models import Agent
from framework.models.agent_models import AgentConfig
from framework.models.memory_policy import MemoryPolicy
from framework.models.prompt_chips import (
    DEFAULT_PROMPT_CHIPS,
    PROMPT_CHIP_LABEL_MAX_LENGTH,
    PROMPT_CHIP_MAX_ITEMS,
    PROMPT_CHIP_PROMPT_MAX_LENGTH,
    PROMPT_CHIP_TARGET_AGENT_NAME_MAX_LENGTH,
    PromptChip,
    effective_prompt_chips,
)


def test_prompt_chip_defaults_preserve_the_existing_welcome_contract() -> None:
    values = [(chip.icon, chip.label, chip.prompt, chip.target_agent_name) for chip in DEFAULT_PROMPT_CHIPS]
    assert values == [
        (
            "calendar",
            "Upcoming meetings",
            "Can you show me my upcoming meetings for the week?",
            "MeetingsAgent",
        ),
        (
            "clipboard_document_check",
            "Outstanding tasks",
            "Which of my tasks are still outstanding?",
            "TasksAgent",
        ),
        ("email", "Recent Emails", "Can you summarize my recent emails?", "EmailsAgent"),
    ]
    assert effective_prompt_chips(None) == list(DEFAULT_PROMPT_CHIPS)


def test_prompt_chip_inheritance_persists_as_sql_null() -> None:
    assert Agent.prompt_chips.type.none_as_null is True


def test_prompt_chip_resolution_distinguishes_inherited_empty_and_overridden() -> None:
    custom = [PromptChip(icon="chat", label="Prepare me", prompt="Summarize my next meeting.")]

    inherited = effective_prompt_chips(None)
    assert inherited == list(DEFAULT_PROMPT_CHIPS)
    assert inherited is not DEFAULT_PROMPT_CHIPS
    assert effective_prompt_chips([]) == []
    assert effective_prompt_chips(custom) == custom
    assert effective_prompt_chips(custom) is not custom


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("label", ""),
        ("label", "   "),
        ("label", " padded"),
        ("prompt", ""),
        ("prompt", "   "),
        ("prompt", "padded "),
        ("target_agent_name", ""),
        ("target_agent_name", "   "),
        ("target_agent_name", " padded"),
    ],
)
def test_prompt_chip_rejects_blank_or_untrimmed_values(field: str, value: str) -> None:
    values = {"icon": "chat", "label": "Label", "prompt": "Prompt", field: value}

    with pytest.raises(ValidationError):
        PromptChip(**values)


def test_prompt_chip_rejects_unsupported_icons() -> None:
    with pytest.raises(ValidationError):
        PromptChip(icon="unsupported", label="Label", prompt="Prompt")


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("label", "l" * (PROMPT_CHIP_LABEL_MAX_LENGTH + 1)),
        ("prompt", "p" * (PROMPT_CHIP_PROMPT_MAX_LENGTH + 1)),
        (
            "target_agent_name",
            "a" * (PROMPT_CHIP_TARGET_AGENT_NAME_MAX_LENGTH + 1),
        ),
    ],
    ids=["label", "prompt", "target-agent-name"],
)
def test_prompt_chip_rejects_values_over_the_contract_limits(field: str, value: str) -> None:
    values = {"icon": "chat", "label": "Label", "prompt": "Prompt", field: value}

    with pytest.raises(ValidationError):
        PromptChip(**values)


def test_prompt_chip_rejects_unknown_fields() -> None:
    with pytest.raises(ValidationError):
        PromptChip(icon="calendar", label="Label", prompt="Prompt", color="blue")


def test_agent_config_preserves_null_empty_and_ordered_prompt_chip_overrides() -> None:
    assert AgentConfig(name="Inherited").prompt_chips is None
    assert AgentConfig(name="Disabled", prompt_chips=[]).prompt_chips == []

    custom = [
        PromptChip(icon="chat", label="First", prompt="First prompt"),
        PromptChip(icon="chat", label="Second", prompt="Second prompt"),
    ]
    assert AgentConfig(name="Custom", prompt_chips=custom).prompt_chips == custom

    with pytest.raises(ValidationError):
        AgentConfig(
            name="Too many",
            prompt_chips=[
                PromptChip(icon="chat", label=f"Chip {index}", prompt="Prompt")
                for index in range(PROMPT_CHIP_MAX_ITEMS + 1)
            ],
        )


@pytest.mark.parametrize(
    ("model", "response_format"),
    [
        ("openai/gpt-5.4-nano", None),
        ("anthropic/claude-sonnet-4-6", {"type": "json_object"}),
    ],
)
def test_agent_mapping_preserves_exact_user_owned_configuration(model: str, response_format: dict | None) -> None:
    row = SimpleNamespace(
        id="agent-1",
        name="Agent",
        description=None,
        icon=None,
        icon_type="heroicon",
        created_by_user_id=None,
        is_system_agent=False,
        sub_agent_count=0,
        llm_config={"model": model, "top_p": 0.8, "response_format": response_format},
        memory_policy=MemoryPolicy(),
        retrieval_mode="both",
        additional_context=None,
        max_turns=10,
        voice="default",
        style="default",
        verbosity="medium",
        kb_retrieval_options={},
        enable_reflection=False,
        max_reflection_attempts=1,
        reflection_model="openai/gpt-5.4",
        image_generation_model=None,
        reflection_criteria=None,
        prompt_chips=[],
        keep_messages=5,
        extra_metadata={},
        created_at=None,
        updated_at=None,
        is_active=True,
    )

    config = agent_model_to_config(row)
    assert config.prompt_chips == []
    assert config.reflection_model == "openai/gpt-5.4"
    assert config.llm_config["model"] == model
    assert config.llm_config.get("response_format") == response_format
    assert config.llm_config["top_p"] == 0.8
