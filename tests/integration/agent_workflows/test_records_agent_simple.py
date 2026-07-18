import pytest

from agents.records_agent import RecordsAgent
from framework.agents.agent import Agent
from framework.models.enums import ExecutionType
from framework.prompts import build_prompt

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
    async def test_records_agent_tool_description_advertises_crm_write_capabilities(self, records_agent):
        description = records_agent.get_tool_definition()["function"]["description"]

        assert "Salesforce/HubSpot/CRM record lookup" in description
        assert "approved record writes" in description
        assert "Syncly GraphQL/warehouse mutations" in description
        assert "not a direct CRM client" in description
        assert "mapped field updates" in description

    @pytest.mark.asyncio
    async def test_records_agent_prompt(self, records_agent):
        # Blocks-only: the role text now lives in the RecordsAgent role block,
        # so assert against the agent's default blocks-composed prompt.
        system_prompt = build_prompt(agent_name=records_agent.name, role=ExecutionType.SUB_AGENT).prompt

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
    async def test_records_agent_prompt_defines_canonical_write_fields(self, records_agent):
        system_prompt = build_prompt(agent_name=records_agent.name, role=ExecutionType.SUB_AGENT).prompt

        assert "use canonical field names" in system_prompt
        assert "accountName" in system_prompt
        assert "firstName" in system_prompt
        assert "lastName" in system_prompt
        assert "get_record_fields" in system_prompt
        assert "provider field names" in system_prompt
        assert "exactly one record" in system_prompt
        assert "create_record" in system_prompt
        assert "batch_create_records" in system_prompt
        assert "This list does not authorize writes" in system_prompt

    @pytest.mark.asyncio
    async def test_records_agent_main_agent_integration(self, records_agent):
        main = Agent(name="MainAgent", description="Main agent for testing")
        main.register_sub_agent(records_agent)

        sub_agents = main.list_sub_agents()
        assert "RecordsAgent" in sub_agents

        main_tools = main.list_tools()
        assert "RecordsAgent" in main_tools
