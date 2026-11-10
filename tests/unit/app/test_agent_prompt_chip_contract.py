from __future__ import annotations

from pydantic import ValidationError
import pytest

from app.endpoints.agents import AgentCreateRequest, AgentUpdateRequest
from framework.models.prompt_chips import PromptChip

pytestmark = pytest.mark.unit

_CHIP = {"icon": "chat", "label": "Prepare me", "prompt": "Summarize my day."}


def test_agent_update_distinguishes_omitted_null_empty_and_override() -> None:
    omitted = AgentUpdateRequest()
    reset = AgentUpdateRequest(prompt_chips=None)
    disabled = AgentUpdateRequest(prompt_chips=[])
    overridden = AgentUpdateRequest(prompt_chips=[_CHIP])

    assert "prompt_chips" not in omitted.updates()
    assert reset.updates() == {"prompt_chips": None}
    assert disabled.updates() == {"prompt_chips": []}
    assert overridden.prompt_chips == [PromptChip(**_CHIP)]

    with pytest.raises(ValidationError):
        AgentUpdateRequest(prompt_chips=[{"icon": "chat", "label": " ", "prompt": "Prompt"}])


def test_agent_create_distinguishes_inherited_empty_and_override() -> None:
    inherited = AgentCreateRequest(name="Inherited", description="Uses the shipped choices")
    disabled = AgentCreateRequest(name="Disabled", description="Shows no choices", prompt_chips=[])
    overridden = AgentCreateRequest(name="Custom", description="Uses custom choices", prompt_chips=[_CHIP])

    assert inherited.prompt_chips is None
    assert disabled.prompt_chips == []
    assert overridden.prompt_chips == [PromptChip(**_CHIP)]
