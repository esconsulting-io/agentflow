from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace

from pydantic import ValidationError
import pytest

from app.endpoints.management import _build_agent_config_response, _build_agent_info
from app.endpoints.shared import AgentConfigUpdate
from app.endpoints.subagents import SubAgentCreateRequest, SubAgentUpdateRequest, _build_sub_agent_response
from framework.models.agent_models import AgentConfig
from framework.models.prompt_chips import DEFAULT_PROMPT_CHIPS, PromptChip
from framework.services.agent_tool_assignment_service import ActiveAgentToolAssignments

pytestmark = pytest.mark.unit


def _assignments(agent_id: str = "agent-1") -> ActiveAgentToolAssignments:
    return ActiveAgentToolAssignments(agent_id=agent_id, agent_name="Agent")


def _runtime_agent(prompt_chips: list[PromptChip] | None) -> SimpleNamespace:
    config = AgentConfig(name="Agent", is_system_agent=False, prompt_chips=prompt_chips)
    return SimpleNamespace(
        name="Agent",
        label=None,
        description="Description",
        icon="sparkles",
        icon_type="heroicon",
        icon_color=None,
        config=config,
        list_sub_agents=lambda: [],
    )


def test_main_agent_config_response_exposes_effective_chips_and_source() -> None:
    inherited = _build_agent_config_response(_runtime_agent(None), [], [], [], [], _assignments())
    disabled = _build_agent_config_response(_runtime_agent([]), [], [], [], [], _assignments())

    assert inherited.prompt_chips == list(DEFAULT_PROMPT_CHIPS)
    assert inherited.prompt_chips_source == "default"
    assert inherited.default_prompt_chips == list(DEFAULT_PROMPT_CHIPS)
    assert inherited.tenant_configurable_llm is False
    assert disabled.prompt_chips == []
    assert disabled.prompt_chips_source == "agent_override"


@pytest.mark.asyncio
async def test_agent_info_exposes_effective_chips_and_source() -> None:
    custom = [PromptChip(icon="chat", label="Prepare me", prompt="Summarize my day.")]

    info = await _build_agent_info(
        _runtime_agent(custom),
        "agent-1",
        _assignments(),
        tenant_override=None,
    )

    assert info.prompt_chips == custom
    assert info.prompt_chips_source == "agent_override"
    assert info.default_prompt_chips == list(DEFAULT_PROMPT_CHIPS)


def test_main_agent_update_distinguishes_omitted_null_empty_and_override() -> None:
    omitted = AgentConfigUpdate()
    reset = AgentConfigUpdate(prompt_chips=None)
    disabled = AgentConfigUpdate(prompt_chips=[])
    overridden = AgentConfigUpdate(
        prompt_chips=[{"icon": "chat", "label": "Prepare me", "prompt": "Summarize my day."}]
    )

    assert "prompt_chips" not in omitted.model_fields_set
    assert "prompt_chips" in reset.model_fields_set
    assert reset.prompt_chips is None
    assert disabled.prompt_chips == []
    assert overridden.prompt_chips == [PromptChip(icon="chat", label="Prepare me", prompt="Summarize my day.")]

    with pytest.raises(ValidationError):
        AgentConfigUpdate(prompt_chips=[{"icon": "chat", "label": " ", "prompt": "Prompt"}])


def test_sub_agent_update_distinguishes_omitted_null_empty_and_override() -> None:
    assert "prompt_chips" not in SubAgentUpdateRequest().model_fields_set
    assert SubAgentUpdateRequest(prompt_chips=None).prompt_chips is None
    assert SubAgentUpdateRequest(prompt_chips=[]).prompt_chips == []
    assert SubAgentUpdateRequest(
        prompt_chips=[{"icon": "chat", "label": "Prepare me", "prompt": "Summarize my day."}]
    ).prompt_chips == [PromptChip(icon="chat", label="Prepare me", prompt="Summarize my day.")]


@pytest.mark.asyncio
async def test_subagent_list_response_exposes_code_owned_model_opt_in() -> None:
    agent = AgentConfig(
        id="system-recommendation-agent",
        name="RecommendationsAgent",
        is_system_agent=True,
        tenant_configurable_llm=True,
        created_at=datetime(2026, 1, 1),
        updated_at=datetime(2026, 1, 1),
    )

    response = await _build_sub_agent_response(
        agent,
        [],
        [],
        [],
        [],
        _assignments("system-recommendation-agent"),
        tenant_override=None,
    )

    assert response.tenant_configurable_llm is True


def test_sub_agent_create_distinguishes_inherited_empty_and_override() -> None:
    assignments = {"tool_ids": [], "kb_ids": [], "skill_ids": [], "artifact_ids": [], "guardrail_ids": []}
    inherited = SubAgentCreateRequest(name="Inherited", description="Uses the shipped choices", **assignments)
    disabled = SubAgentCreateRequest(name="Disabled", description="Shows no choices", prompt_chips=[], **assignments)
    overridden = SubAgentCreateRequest(
        name="Custom",
        description="Uses custom choices",
        prompt_chips=[{"icon": "chat", "label": "Prepare me", "prompt": "Summarize my day."}],
        **assignments,
    )

    assert inherited.prompt_chips is None
    assert disabled.prompt_chips == []
    assert overridden.prompt_chips == [PromptChip(icon="chat", label="Prepare me", prompt="Summarize my day.")]


@pytest.mark.asyncio
async def test_sub_agent_responses_expose_effective_chips_and_source() -> None:
    now = datetime(2026, 7, 18)
    agent = AgentConfig(
        id="agent-1",
        name="Agent",
        description="Description",
        is_system_agent=False,
        prompt_chips=[],
        created_at=now,
        updated_at=now,
    )

    response = await _build_sub_agent_response(agent, [], [], [], [], _assignments(), tenant_override=None)

    assert response.prompt_chips == []
    assert response.prompt_chips_source == "agent_override"
