"""Make a code agent admin-only for one test, as ``admin_only=True`` on its decorator would."""

import pytest

from agentflow_core.agents.agent import Agent, AgentDefinition


def declare_admin_only(monkeypatch: pytest.MonkeyPatch, agent_class: type[Agent]) -> None:
    """Only verified administrators list, run or delegate to ``agent_class`` until the test ends."""
    monkeypatch.setattr(agent_class, "_agent_definition", AgentDefinition(access="admins"))
