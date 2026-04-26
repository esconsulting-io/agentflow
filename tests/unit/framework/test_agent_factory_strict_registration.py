from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from framework.agents.agent_factory import AgentFactory


@pytest.mark.asyncio
async def test_create_from_db_raises_on_missing_system_agent_implementation():
    original_implementations = AgentFactory.list_implementations()
    try:
        AgentFactory.clear_registrations()
        agent_data = SimpleNamespace(
            name="UnknownSystemAgent",
            implementation_type="system",
        )
        mock_db = SimpleNamespace(get_agent=AsyncMock(return_value=agent_data))

        with (
            patch(
                "framework.agents.agent_factory.get_database",
                new=AsyncMock(return_value=mock_db),
            ),
            patch.object(AgentFactory, "ensure_implementations_registered", return_value=None),
            pytest.raises(ValueError, match="Invariant violation: missing implementation"),
        ):
            await AgentFactory.create_from_db("agent_123")
    finally:
        AgentFactory.clear_registrations()
        for name, impl in original_implementations.items():
            AgentFactory.register_implementation(name, impl)


def test_register_agent_implementations_uses_decorator_names():
    from agents import register_agent_implementations
    from agents.jedi_agent import JediAgent
    from agents.main_agent import MainAgent

    original_implementations = AgentFactory.list_implementations()
    try:
        AgentFactory.clear_registrations()
        register_agent_implementations()

        implementations = AgentFactory.list_implementations()
        assert implementations["MainAgent"] is MainAgent
        assert implementations["JediAgent"] is JediAgent
    finally:
        AgentFactory.clear_registrations()
        for name, impl in original_implementations.items():
            AgentFactory.register_implementation(name, impl)
