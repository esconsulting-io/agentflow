import pytest

from agents.records_agent import RecordsAgent
from framework.agents.agent import Agent

pytestmark = [
    pytest.mark.integration,
    pytest.mark.sub_agents,
]


class TestRecordsAgentSimple:
    @pytest.fixture(scope="function")
    async def records_agent(self):
        return RecordsAgent()

    @pytest.mark.asyncio
    async def test_records_agent_creation(self, records_agent):
        assert records_agent.name == "RecordsAgent"
        assert "account" in records_agent.description.lower()
        assert records_agent.icon == "table_cells"
        assert hasattr(records_agent, "tool_manager")

    @pytest.mark.asyncio
    async def test_records_agent_prompt(self, records_agent):
        system_prompt = records_agent.system_prompt

        assert "records" in system_prompt.lower()
        assert "accounts" in system_prompt.lower()
        assert "opportunities" in system_prompt.lower()
        assert "contacts" in system_prompt.lower()
        assert "search_records" in system_prompt
        assert "list_records" in system_prompt
        assert "get_record" in system_prompt
        assert "get_record_fields" in system_prompt
        assert "list_views" in system_prompt
        assert "get_view" in system_prompt
        assert "healthFlag" in system_prompt

    @pytest.mark.asyncio
    async def test_records_agent_master_agent_integration(self, records_agent):
        master = Agent(name="MasterAgent", description="Master agent for testing")
        master.register_sub_agent(records_agent)

        sub_agents = master.list_sub_agents()
        assert "RecordsAgent" in sub_agents

        master_tools = master.list_tools()
        assert "RecordsAgent" in master_tools
