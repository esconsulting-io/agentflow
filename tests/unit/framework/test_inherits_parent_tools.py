"""``AgentFactory.inherits_parent_tools`` powers the sub-agent picker filter.

Agents that inherit their dispatching parent's tool scope (DefaultSubAgent)
carry no tools of their own and are unusable as a chat root, so the sub-agents
list surfaces the flag for the frontend to exclude them from the picker.
"""

from __future__ import annotations

import pytest

from framework.agents.agent_factory import AgentFactory

pytestmark = pytest.mark.unit


def test_default_sub_agent_inherits_parent_tools() -> None:
    assert AgentFactory.inherits_parent_tools("DefaultSubAgent") is True


def test_main_agent_does_not_inherit_parent_tools() -> None:
    assert AgentFactory.inherits_parent_tools("MainAgent") is False


def test_unknown_or_user_created_agent_does_not_inherit_parent_tools() -> None:
    # User-created sub-agents have no code implementation class registered.
    assert AgentFactory.inherits_parent_tools("SomeUserCreatedSubAgent") is False
