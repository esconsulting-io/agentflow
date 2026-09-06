from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.endpoints import meta
from config.settings import MAIN_AGENT_NAME
from framework.agents.registry_errors import AgentRegistryUnavailable
from framework.models.prompt_chips import DEFAULT_PROMPT_CHIPS, PromptChip

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def stub_skill_counts(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    skill_counts = AsyncMock(side_effect=lambda _db, agent_ids: dict.fromkeys(agent_ids, 0))
    monkeypatch.setattr(meta, "get_database", AsyncMock(return_value=object()))
    monkeypatch.setattr(meta, "count_skills_by_agent_ids", skill_counts)
    return skill_counts


@pytest.mark.asyncio
async def test_list_agents_fails_when_main_agent_cannot_load(monkeypatch: pytest.MonkeyPatch) -> None:
    registry = SimpleNamespace(
        list_active_agents=AsyncMock(
            return_value=[SimpleNamespace(id="main-id", name=MAIN_AGENT_NAME, prompt_chips=None)]
        ),
        get_agents_by_id=AsyncMock(
            return_value=SimpleNamespace(
                agents_by_id={},
                errors_by_id={"main-id": KeyError("main-id")},
                visible_tool_counts_by_agent_id={},
            )
        ),
    )

    monkeypatch.setattr(meta, "get_agent_registry", lambda: registry)
    monkeypatch.setattr(meta, "get_agent_display_name_overrides", AsyncMock(return_value={}))

    with pytest.raises(AgentRegistryUnavailable) as exc_info:
        await meta.list_agents()

    assert exc_info.value.to_details() == {
        "operation": "list_agents",
        "agent_id": "main-id",
        "agent_name": MAIN_AGENT_NAME,
    }


@pytest.mark.asyncio
async def test_list_agents_exposes_resource_counts(
    monkeypatch: pytest.MonkeyPatch,
    stub_skill_counts: AsyncMock,
) -> None:
    custom_chip = PromptChip(icon="chat", label="Prepare me", prompt="Summarize my day.")
    configs = [
        SimpleNamespace(id="main-id", is_system_agent=True, prompt_chips=None),
        SimpleNamespace(id="default-id", is_system_agent=True, prompt_chips=[custom_chip]),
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

    registry = SimpleNamespace(
        list_active_agents=AsyncMock(return_value=configs),
        get_agents_by_id=AsyncMock(
            return_value=SimpleNamespace(
                agents_by_id=runtime_agents,
                errors_by_id={},
                visible_tool_counts_by_agent_id={"main-id": 1, "default-id": 0},
            )
        ),
    )

    monkeypatch.setattr(meta, "get_agent_registry", lambda: registry)
    monkeypatch.setattr(meta, "get_agent_display_name_overrides", AsyncMock(return_value={}))
    stub_skill_counts.side_effect = None
    stub_skill_counts.return_value = {"main-id": 3, "default-id": 0}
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
    assert [agent["skill_count"] for agent in result] == [3, 0]
    assert result[0]["prompt_chips"] == [chip.model_dump() for chip in DEFAULT_PROMPT_CHIPS]
    assert result[0]["prompt_chips_source"] == "default"
    assert result[0]["default_prompt_chips"] == [chip.model_dump() for chip in DEFAULT_PROMPT_CHIPS]
    assert result[1]["prompt_chips"] == [custom_chip.model_dump()]
    assert result[1]["prompt_chips_source"] == "agent_override"
    assert result[1]["default_prompt_chips"] == [chip.model_dump() for chip in DEFAULT_PROMPT_CHIPS]


@pytest.mark.asyncio
async def test_list_agents_keeps_user_created_sub_agents_eligible_for_chat_root(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    configs = [
        SimpleNamespace(id="system-id", name="HiddenSystem", is_system_agent=True, prompt_chips=None),
        SimpleNamespace(id="created-id", name="CreatedAgent", is_system_agent=False, prompt_chips=None),
    ]
    runtime_agents = {
        config.id: SimpleNamespace(
            name=config.name,
            label=config.name,
            to_dict=lambda name=config.name: {"name": name, "role": "sub_agent"},
        )
        for config in configs
    }
    registry = SimpleNamespace(
        list_active_agents=AsyncMock(return_value=configs),
        get_agents_by_id=AsyncMock(
            return_value=SimpleNamespace(
                agents_by_id=runtime_agents,
                errors_by_id={},
                visible_tool_counts_by_agent_id={"system-id": 1, "created-id": 1},
            )
        ),
    )

    monkeypatch.setattr(meta, "get_agent_registry", lambda: registry)
    monkeypatch.setattr(meta, "get_agent_display_name_overrides", AsyncMock(return_value={}))
    monkeypatch.setattr(meta, "_is_hidden_sub_agent", lambda _agent: True)
    monkeypatch.setattr(meta.AgentFactory, "inherits_parent_tools", lambda _name: False)

    result = await meta.list_agents()

    assert [(agent["name"], agent["can_be_chat_root"]) for agent in result] == [("CreatedAgent", True)]
