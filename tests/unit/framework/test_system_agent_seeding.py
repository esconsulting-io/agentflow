from agents import register_agent_implementations
from framework.agents.agent_factory import AgentFactory
from framework.agents.sub_agent import SubAgent
from framework.bootstrap.tenant_bootstrap import _build_agent_data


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

    assert "RecordsAgent" in child_names
    assert "MeetingsAgent" in child_names
    assert "EmailsAgent" in child_names


def test_agent_bootstrap_persists_all_capability_flags():
    agent_data = _build_agent_data(
        "CapabilityAgent",
        {
            "description": "test",
            "enable_planning": True,
            "enable_retrieval": True,
            "enable_reflection": True,
        },
    )

    assert agent_data["enable_planning"] is True
    assert agent_data["enable_retrieval"] is True
    assert agent_data["enable_reflection"] is True
