from agents import register_agent_implementations
from core.tenant_bootstrap import _build_agent_data
from framework.agents.agent_factory import AgentFactory
from framework.agents.sub_agent import SubAgent


def test_mainagent_relationship_sync_uses_explicit_master_agent_metadata():
    register_agent_implementations()
    implementations = AgentFactory.list_implementations()

    child_names = []
    for _name, cls in implementations.items():
        if not issubclass(cls, SubAgent):
            continue
        if "MainAgent" not in getattr(cls, "_master_agent_names", []):
            continue
        config = cls._agent_config.model_dump()
        agent_data = _build_agent_data(cls, config)
        child_names.append(agent_data["name"])

    assert "RecordsAgent" in child_names
    assert "MeetingsAgent" in child_names
    assert "EmailsAgent" in child_names
