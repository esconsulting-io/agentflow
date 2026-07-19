from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.endpoints import meta
from framework.models.prompt_chips import DEFAULT_PROMPT_CHIPS, PromptChip

pytestmark = pytest.mark.unit


@pytest.mark.asyncio
async def test_list_agents_exposes_direct_chat_root_eligibility(monkeypatch: pytest.MonkeyPatch) -> None:
    custom_chip = PromptChip(icon="chat", label="Prepare me", prompt="Summarize my day.")
    configs = [
        SimpleNamespace(id="main-id", prompt_chips=None),
        SimpleNamespace(id="default-id", prompt_chips=[custom_chip]),
    ]
    runtime_agents = {
        "main-id": SimpleNamespace(
            name="MainAgent",
            label="AI Agent",
            to_dict=lambda: {"name": "MainAgent", "role": "agent"},
        ),
        "default-id": SimpleNamespace(
            name="DefaultSubAgent",
            label="Default Sub-Agent",
            to_dict=lambda: {"name": "DefaultSubAgent", "role": "sub_agent"},
        ),
    }

    async def fake_get_agent_by_id(agent_id: str, *, use_cache: bool = True) -> object:  # noqa: ARG001
        return runtime_agents[agent_id]

    registry = SimpleNamespace(
        list_active_agents=AsyncMock(return_value=configs),
        get_agent_by_id=fake_get_agent_by_id,
    )

    monkeypatch.setattr(meta, "get_agent_registry", lambda: registry)
    monkeypatch.setattr(meta, "get_database", AsyncMock(return_value=object()))
    monkeypatch.setattr(
        meta,
        "get_active_agent_tool_assignments",
        AsyncMock(
            return_value={
                "main-id": SimpleNamespace(tool_count=1),
                "default-id": SimpleNamespace(tool_count=0),
            }
        ),
    )
    monkeypatch.setattr(meta, "get_agent_display_name_overrides", AsyncMock(return_value={}))
    monkeypatch.setattr(
        meta.AgentFactory,
        "inherits_parent_tools",
        lambda agent_name: agent_name == "DefaultSubAgent",
    )

    result = await meta.list_agents()

    assert [(agent["name"], agent["can_be_chat_root"]) for agent in result] == [
        ("MainAgent", True),
        ("DefaultSubAgent", False),
    ]
    assert result[0]["prompt_chips"] == [chip.model_dump() for chip in DEFAULT_PROMPT_CHIPS]
    assert result[0]["prompt_chips_source"] == "default"
    assert result[0]["default_prompt_chips"] == [chip.model_dump() for chip in DEFAULT_PROMPT_CHIPS]
    assert result[1]["prompt_chips"] == [custom_chip.model_dump()]
    assert result[1]["prompt_chips_source"] == "agent_override"
    assert result[1]["default_prompt_chips"] == [chip.model_dump() for chip in DEFAULT_PROMPT_CHIPS]
