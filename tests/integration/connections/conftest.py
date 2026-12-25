"""Fixtures for connection tests: a registered provider and its fake HTTP boundary."""

from collections.abc import Iterator

import pytest

from agentflow_core.context.tool_context import clear_context
from agentflow_core.database.connection import set_current_tenant
from agentflow_core.tools.registry import tool_registry
from tests.fixtures.connections import connection_environment, connection_provider, fake_provider  # noqa: F401
from tests.fixtures.prerequisites import session_tenant


@pytest.fixture
def registered_tools() -> Iterator[list[str]]:
    """Names of tools a test registers; each is removed from the registry afterwards."""
    names: list[str] = []
    yield names
    for name in names:
        registered = tool_registry._tools_by_name.pop(name, None)
        if registered is not None:
            tool_registry._tools_by_id.pop(registered.id, None)


@pytest.fixture
def bound_connection_tenant() -> Iterator[None]:
    """Bind the session tenant; afterwards clear the tool context and the broker's local refresh locks."""
    set_current_tenant(session_tenant())
    try:
        yield
    finally:
        clear_context()
        set_current_tenant(None)
