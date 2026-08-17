from pydantic import BaseModel
import pytest

from app.endpoints.agent_lab import AgentLabTarget
from app.endpoints.shared import AgentConfigResponse
from app.endpoints.subagents import SubAgentConfigResponse, SubAgentResponse
from framework.models.agent_models import AGENT_TOOL_COUNT_DESCRIPTION, AgentInfo


@pytest.mark.parametrize(
    "response_model",
    [AgentInfo, AgentLabTarget, SubAgentResponse, SubAgentConfigResponse, AgentConfigResponse],
)
def test_tool_count_response_schema_uses_canonical_description(response_model: type[BaseModel]) -> None:
    assert response_model.model_json_schema()["properties"]["tool_count"]["description"] == AGENT_TOOL_COUNT_DESCRIPTION
