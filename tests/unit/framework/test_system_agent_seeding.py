from types import SimpleNamespace

import pytest

from agentflow_core.agents.agent import Agent
from agentflow_core.agents.agent_factory import AgentFactory
from agentflow_core.agents.sub_agent import SubAgent
from agentflow_core.bootstrap import tenant_bootstrap
from agentflow_core.bootstrap.tenant_bootstrap import _build_agent_data
from agentflow_core.bundled.agents import register_agent_implementations
from agentflow_core.catalog.agent_mapping import tenant_configurable_llm_from_metadata
from agentflow_core.decorators.agent import agent
from agentflow_core.decorators.sub_agent import sub_agent
from agentflow_core.models.agent_models import TENANT_CONFIGURABLE_LLM_METADATA_KEY, AgentConfig


def test_mainagent_relationship_sync_uses_explicit_parent_agent_metadata():
    register_agent_implementations()
    implementations = AgentFactory.list_implementations()

    child_names = []
    for name, cls in implementations.items():
        if not issubclass(cls, SubAgent):
            continue
        if "MainAgent" not in cls._sub_agent_definition.parents:
            continue
        agent_data = _build_agent_data(name, cls._agent_config)
        child_names.append(agent_data["name"])

    assert {"DefaultSubAgent", "ResearchAgent"} <= set(child_names)
    assert "SlackAgent" not in child_names


def test_agent_bootstrap_persists_response_defaults():
    agent_data = _build_agent_data(
        "StyledAgent",
        AgentConfig(name="StyledAgent", description="test", voice="friendly", style="balanced", verbosity="low"),
    )

    assert agent_data["voice"] == "friendly"
    assert agent_data["style"] == "balanced"
    assert agent_data["verbosity"] == "low"


def test_agent_bootstrap_persists_display_label_metadata():
    agent_data = _build_agent_data(
        "AnalyticsAgent", AgentConfig(name="AnalyticsAgent", description="test", label="Analytics", icon_color="blue")
    )

    assert agent_data["metadata"]["label"] == "Analytics"
    assert agent_data["metadata"]["icon_color"] == "blue"


def test_registered_system_agent_decorator_labels_flow_through_bootstrap():
    register_agent_implementations()

    for name, cls in AgentFactory.list_implementations().items():
        config = cls._agent_config
        assert config.label is not None, name

        agent_data = _build_agent_data(name, config)

        assert agent_data["metadata"]["label"] == config.label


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
    from agentflow_core.tools.registry import tool_registry

    monkeypatch.setattr(tool_registry, "register_sub_agent_evictability", lambda *_args: None)

    @sub_agent(
        name="RecommendationContractAgent",
        parents="MainAgent",
        tenant_configurable_llm=True,
        exclude_prompt_block_ids=("citations", "current_conversation"),
        icon="cpu_chip",
    )
    class RecommendationContractAgent(SubAgent):
        """Fixture RecommendationContractAgent."""

    assert RecommendationContractAgent._agent_config.tenant_configurable_llm is True
    assert RecommendationContractAgent._agent_config.exclude_prompt_block_ids == (
        "citations",
        "current_conversation",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("already_editable", [False, True])
async def test_agent_bootstrap_preserves_saved_model_after_opt_in(monkeypatch, already_editable):
    monkeypatch.setattr("agentflow_core.bootstrap.tenant_bootstrap.AgentDefinitionStore", lambda db: db)

    @agent(
        tenant_configurable_llm=True,
        llm_config={"model": "openai/gpt-5.4-mini"},
        icon="cpu_chip",
    )
    class TenantModelOptInAgent(Agent):
        """A standalone system agent with a tenant-editable model."""

    opted_in = TenantModelOptInAgent._agent_config
    assert opted_in is not None
    opted_out = AgentConfig(name="TenantModelOptOutAgent")
    implementations = {
        opted_in.name: TenantModelOptInAgent,
        opted_out.name: type(opted_out.name, (SubAgent,), {"_agent_config": opted_out}),
    }
    monkeypatch.setattr(AgentFactory, "list_implementations", classmethod(lambda _cls: implementations))

    existing_rows = [
        SimpleNamespace(
            name=name,
            is_system_agent=True,
            metadata={TENANT_CONFIGURABLE_LLM_METADATA_KEY: already_editable},
            llm_config={"model": "openai/gpt-5.4", "temperature": 0.2},
        )
        for name in implementations
    ]

    class _Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc):
            return False

        async def execute(self, _statement, _params):
            return existing_rows

    class _DB:
        def __init__(self):
            self.upserts = {}

        def async_session_factory(self):
            return _Session()

        async def upsert_agents(self, agents_data, *, preserve_system_overrides):
            self.upserts = {data["name"]: dict(data) for data in agents_data}

    db = _DB()
    assert await tenant_bootstrap._upsert_system_agents(db) == 2

    opted_in_data = db.upserts[opted_in.name]
    assert opted_in_data["metadata"][TENANT_CONFIGURABLE_LLM_METADATA_KEY] is True
    if already_editable:
        assert "llm_config" not in opted_in_data
    else:
        assert opted_in_data["llm_config"]["model"] == "openai/gpt-5.4-mini"
    opted_out_data = db.upserts[opted_out.name]
    assert opted_out_data["llm_config"] == {}
    assert opted_out_data["metadata"][TENANT_CONFIGURABLE_LLM_METADATA_KEY] is False


@pytest.mark.asyncio
async def test_agent_bootstrap_rejects_model_opt_in_on_main_agent(monkeypatch):
    from agentflow_core.config.agent_identity import MAIN_AGENT_NAME

    config = AgentConfig(name=MAIN_AGENT_NAME, tenant_configurable_llm=True)
    implementation = SimpleNamespace(_agent_config=config)
    monkeypatch.setattr(
        AgentFactory, "list_implementations", classmethod(lambda _cls: {MAIN_AGENT_NAME: implementation})
    )
    with pytest.raises(ValueError, match="cannot opt into tenant-configurable llm_config"):
        await tenant_bootstrap._upsert_system_agents(object())
