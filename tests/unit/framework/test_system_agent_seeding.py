from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from agents import register_agent_implementations
from config.settings import DEFAULT_AGENT_LLM_CONFIG
from framework.agents.agent_factory import AgentFactory
from framework.agents.sub_agent import SubAgent
from framework.bootstrap import tenant_bootstrap
from framework.bootstrap.tenant_bootstrap import _build_agent_data, _merge_existing_agent_metadata
from framework.database.agent_mapping import tenant_configurable_llm_from_metadata
from framework.decorators.sub_agent import sub_agent
from framework.models.agent_models import TENANT_CONFIGURABLE_LLM_METADATA_KEY, AgentConfig


@pytest.mark.parametrize(("config", "expected_turns"), [({}, 25), ({"max_turns": 10}, 10)])
def test_agent_bootstrap_defaults_turn_limit_and_preserves_explicit_limit(config, expected_turns):
    agent_data = _build_agent_data("TurnBudgetAgent", config)

    assert agent_data["max_turns"] == expected_turns


def test_mainagent_relationship_sync_uses_explicit_parent_agent_metadata():
    register_agent_implementations()
    implementations = AgentFactory.list_implementations()

    child_names = []
    for name, cls in implementations.items():
        if not issubclass(cls, SubAgent):
            continue
        if "MainAgent" not in getattr(cls, "_parent_agent_names", []):
            continue
        agent_data = _build_agent_data(name, cls._agent_config.model_dump())
        child_names.append(agent_data["name"])

    assert {"DefaultSubAgent", "ResearchAgent", "SlackAgent"} <= set(child_names)


def test_agent_bootstrap_persists_capability_flags():
    agent_data = _build_agent_data(
        "CapabilityAgent",
        {
            "description": "test",
            "enable_reflection": True,
        },
    )

    assert agent_data["enable_reflection"] is True
    assert agent_data["voice"] == "default"
    assert agent_data["style"] == "default"
    assert agent_data["verbosity"] == "medium"


def test_agent_bootstrap_persists_response_defaults():
    agent_data = _build_agent_data(
        "StyledAgent",
        {
            "description": "test",
            "voice": "friendly",
            "style": "balanced",
            "verbosity": "low",
        },
    )

    assert agent_data["voice"] == "friendly"
    assert agent_data["style"] == "balanced"
    assert agent_data["verbosity"] == "low"


def test_agent_bootstrap_persists_display_label_metadata():
    agent_data = _build_agent_data(
        "AnalyticsAgent",
        {
            "description": "test",
            "label": "Analytics",
            "icon_color": "blue",
        },
    )

    assert agent_data["metadata"]["label"] == "Analytics"
    assert agent_data["metadata"]["icon_color"] == "blue"


def test_registered_system_agent_decorator_labels_flow_through_bootstrap():
    register_agent_implementations()

    for name, cls in AgentFactory.list_implementations().items():
        config = cls._agent_config
        assert config.label is not None, name

        agent_data = _build_agent_data(name, config.model_dump())

        assert agent_data["metadata"]["label"] == config.label


def test_agent_bootstrap_merges_display_metadata_without_dropping_existing_keys():
    class ExistingAgent:
        metadata = {
            "animation_type": "pulse",
            "label": "Old label",
        }

    agent_data = _build_agent_data(
        "AnalyticsAgent",
        {
            "description": "test",
            "label": "Analytics",
            "icon_color": "blue",
        },
    )

    _merge_existing_agent_metadata(agent_data, ExistingAgent())

    assert agent_data["metadata"] == {
        "animation_type": "pulse",
        "label": "Analytics",
        "icon_color": "blue",
        TENANT_CONFIGURABLE_LLM_METADATA_KEY: False,
    }


def test_agent_bootstrap_never_overwrites_the_tenant_require_approval_override():
    """A redeploy re-runs bootstrap; the admin's approval choice must survive it.

    ``require_approval`` is tenant-owned for every sub-agent (the decorator is
    only the default), so convergence keeps the stored value even when the
    code-owned metadata carries one.
    """

    class ExistingAgent:
        metadata = {
            "label": "Old label",
            "require_approval": True,
        }

    agent_data = _build_agent_data(
        "AnalyticsAgent",
        {
            "description": "test",
            "label": "Analytics",
        },
    )
    agent_data["metadata"]["require_approval"] = False

    _merge_existing_agent_metadata(agent_data, ExistingAgent())

    assert agent_data["metadata"] == {
        "label": "Analytics",
        "require_approval": True,
        TENANT_CONFIGURABLE_LLM_METADATA_KEY: False,
    }


def test_agent_config_rejects_coerced_opt_in_and_duplicate_prompt_exclusions():
    from pydantic import ValidationError

    with pytest.raises(ValidationError, match="tenant_configurable_llm"):
        AgentConfig(name="InvalidOptInAgent", tenant_configurable_llm="true")
    with pytest.raises(ValidationError, match="duplicate exclude_prompt_block_ids"):
        AgentConfig(name="InvalidExclusionsAgent", exclude_prompt_block_ids=("citations", "citations"))
    assert tenant_configurable_llm_from_metadata({TENANT_CONFIGURABLE_LLM_METADATA_KEY: True}) is True
    with pytest.raises(ValueError, match="must be a boolean"):
        tenant_configurable_llm_from_metadata({TENANT_CONFIGURABLE_LLM_METADATA_KEY: "true"})


def test_subagent_decorator_persists_model_opt_in_and_default_exclusions(monkeypatch):
    from framework.registry import tool_registry

    monkeypatch.setattr(tool_registry, "register_sub_agent_evictability", lambda *_args: None)

    @sub_agent(
        name="RecommendationContractAgent",
        parents="MainAgent",
        tenant_configurable_llm=True,
        exclude_prompt_block_ids=("citations", "current_conversation"),
    )
    class RecommendationContractAgent(SubAgent):
        pass

    assert RecommendationContractAgent._agent_config.tenant_configurable_llm is True
    assert RecommendationContractAgent._agent_config.exclude_prompt_block_ids == (
        "citations",
        "current_conversation",
    )


@pytest.mark.asyncio
async def test_agent_bootstrap_preserves_model_only_for_opted_in_system_agents(monkeypatch):
    opted_in = AgentConfig(name="TenantModelOptInAgent", tenant_configurable_llm=True)
    opted_out = AgentConfig(name="TenantModelOptOutAgent")
    implementations = {
        opted_in.name: type(opted_in.name, (SubAgent,), {"_agent_config": opted_in}),
        opted_out.name: type(opted_out.name, (SubAgent,), {"_agent_config": opted_out}),
    }
    monkeypatch.setattr(AgentFactory, "list_implementations", classmethod(lambda _cls: implementations))

    existing_rows = {
        name: SimpleNamespace(
            is_system_agent=True,
            metadata={TENANT_CONFIGURABLE_LLM_METADATA_KEY: True},
            llm_config={**DEFAULT_AGENT_LLM_CONFIG, "temperature": 0.2},
            enable_reflection=False,
            retrieval_mode="both",
            max_reflection_attempts=3,
            reflection_model=None,
            image_generation_model=None,
            reflection_criteria=None,
        )
        for name in implementations
    }
    monkeypatch.setattr(
        tenant_bootstrap,
        "_get_existing_agent_row_by_name",
        AsyncMock(side_effect=lambda _db, name: existing_rows[name]),
    )

    class _DB:
        def __init__(self):
            self.upserts = {}

        async def upsert_agent(self, data):
            self.upserts[data["name"]] = dict(data)

    db = _DB()
    assert await tenant_bootstrap._upsert_system_agents(db) == 2

    assert "llm_config" not in db.upserts[opted_in.name]
    opted_out_data = db.upserts[opted_out.name]
    assert opted_out_data["llm_config"] == DEFAULT_AGENT_LLM_CONFIG
    assert opted_out_data["metadata"][TENANT_CONFIGURABLE_LLM_METADATA_KEY] is False


@pytest.mark.asyncio
async def test_agent_bootstrap_rejects_model_opt_in_on_root_agents(monkeypatch):
    config = AgentConfig(name="RootModelOptInAgent", tenant_configurable_llm=True)
    root_implementation = type(config.name, (), {"_agent_config": config})
    monkeypatch.setattr(
        AgentFactory,
        "list_implementations",
        classmethod(lambda _cls: {config.name: root_implementation}),
    )

    with pytest.raises(ValueError, match="cannot opt into tenant-configurable llm_config"):
        await tenant_bootstrap._upsert_system_agents(object())
