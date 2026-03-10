from framework.agents.sub_agent import SubAgent
from scripts.seed_system_agents import build_agent_data, discover_agent_classes


def test_mainagent_relationship_sync_uses_explicit_master_agent_metadata():
    discovered = discover_agent_classes()

    child_names = [
        build_agent_data(cls, config)["name"]
        for _, cls, config in discovered
        if issubclass(cls, SubAgent)
        and "MainAgent"
        in getattr(cls, "_sub_agent_registration", {}).get(
            "target_master_agent_names", []
        )
    ]

    assert "RecordsAgent" in child_names
    assert "MeetingsAgent" in child_names
    assert "EmailsAgent" in child_names
    assert "SalesforceAgent" not in child_names
