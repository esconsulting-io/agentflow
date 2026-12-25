from __future__ import annotations

from pydantic import ValidationError
import pytest

from agentflow_core.agents.agent import Agent
from agentflow_core.database.migration_models import Agent as AgentRow
from agentflow_core.models.agent_models import AgentConfig


def test_retired_message_count_is_rejected_by_agent_configuration() -> None:
    with pytest.raises(ValidationError):
        AgentConfig(name="ConfiguredAgent", max_conversation_messages=1)

    with pytest.raises(ValidationError):
        Agent(name="ConfiguredAgent", max_conversation_messages=1)


def test_retired_message_count_is_not_in_persistence_schema() -> None:
    assert "max_conversation_messages" not in AgentRow.__table__.columns
