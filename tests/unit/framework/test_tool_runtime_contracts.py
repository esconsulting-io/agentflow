import pytest

from framework.models.executable import EventType
from framework.services.tool_service import ToolData, tool_runtime_from_data
from framework.tools.tool import Tool

pytestmark = pytest.mark.unit


@pytest.mark.asyncio
async def test_framework_injected_tool_kwargs_are_hidden_from_public_schema_but_supplied_at_runtime():
    seen: dict[str, str | None] = {}

    def needs_runtime_call_id(query: str, call_id: str) -> dict[str, str | None]:
        seen["query"] = query
        seen["call_id"] = call_id
        return {"call_id": call_id}

    tool = Tool(name="needs_runtime_call_id", description="Runtime kwarg probe", func=needs_runtime_call_id)

    schema = tool.input_schema_openai
    assert "query" in schema["properties"]
    assert "call_id" not in schema["properties"]
    assert schema["required"] == ["query"]

    events = [
        event
        async for event in tool.run(
            input={"query": "hello"},
            call_id="tool_runtime_1",
            conversation_id="conv_runtime",
            stream=False,
        )
    ]

    assert seen == {"query": "hello", "call_id": "tool_runtime_1"}
    assert events[-1].type == EventType.END
    assert events[-1].content["result"] == {"call_id": "tool_runtime_1"}


def test_business_conversation_id_remains_public_tool_parameter():
    def filters_by_conversation(conversation_id: str, query: str = "") -> dict[str, str]:
        return {"conversation_id": conversation_id, "query": query}

    tool = Tool(name="filters_by_conversation", description="Business argument probe", func=filters_by_conversation)

    schema = tool.input_schema_openai
    assert "conversation_id" in schema["properties"]
    assert "query" in schema["properties"]
    assert schema["required"] == ["conversation_id"]


def test_persisted_tool_runtime_restores_credentials_without_exposing_secret():
    data = ToolData(
        id="tool-runtime-credentials",
        name="persisted_credential_tool",
        description="Persisted credential probe",
        function_code="def persisted_credential_tool() -> dict:\n    return {'ok': True}\n",
        configuration={
            "secure_execution": False,
            "credentials": {"token": "secret-token"},
            "client_dependencies": ["example_crm"],
        },
    )

    tool = tool_runtime_from_data(data)

    assert tool.credentials == {"token": "secret-token"}
    assert tool.client_dependencies == ("example_crm",)
    assert tool.to_dict()["has_credentials"] is True
    assert "credentials" not in tool.to_dict()


def test_framework_agents_public_import_exports_subagent():
    from framework.agents import Agent, SubAgent

    assert Agent.__name__ == "Agent"
    assert SubAgent.__name__ == "SubAgent"
