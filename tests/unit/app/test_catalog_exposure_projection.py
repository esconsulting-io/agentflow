from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.endpoints.catalog_exposure import (
    exposed_artifact_assignment_ids_by_agent,
    exposed_tool_assignment_ids,
)
from framework.extensions import register_catalog_exposure_policy
from framework.extensions.contributions import extension_contribution_registry
from framework.services.agent_tool_assignment_service import ActiveAgentToolAssignments

pytestmark = [pytest.mark.unit, pytest.mark.fast]


class _Result:
    def __init__(self, rows: list[SimpleNamespace]) -> None:
        self._rows = rows

    def fetchall(self) -> list[SimpleNamespace]:
        return self._rows


class _Session:
    def __init__(self, rows: list[SimpleNamespace]) -> None:
        self._rows = rows
        self.execute_count = 0
        self.parameters: dict | None = None

    async def __aenter__(self):
        return self

    async def __aexit__(self, _exc_type, _exc, _traceback):
        return False

    async def execute(self, _statement, parameters):
        self.execute_count += 1
        self.parameters = parameters
        return _Result(self._rows)


class _Database:
    def __init__(self, session: _Session) -> None:
        self._session = session

    def async_session_factory(self) -> _Session:
        return self._session


def test_tool_assignment_projection_hides_only_client_ids() -> None:
    assignments = ActiveAgentToolAssignments(
        agent_id="agent-1",
        agent_name="AgentOne",
        tool_ids=("tool-visible", "tool-hidden"),
        tool_fingerprints=(("visible_tool", "visible-fingerprint"), ("hidden_tool", "hidden-fingerprint")),
    )
    snapshot = extension_contribution_registry.snapshot()
    try:
        register_catalog_exposure_policy("test.catalog", hidden_tools={"hidden_tool"})

        projected = exposed_tool_assignment_ids(assignments)
    finally:
        extension_contribution_registry.restore(snapshot)

    assert projected == ["tool-visible"]
    assert assignments.tool_names == ("visible_tool", "hidden_tool")


@pytest.mark.asyncio
async def test_artifact_assignment_projection_uses_one_lookup_for_many_agents() -> None:
    hidden_id = "11111111-1111-4111-8111-111111111111"
    visible_id = "22222222-2222-4222-8222-222222222222"
    session = _Session(
        [
            SimpleNamespace(id=hidden_id, name="hidden_artifact"),
            SimpleNamespace(id=visible_id, name="visible_artifact"),
        ]
    )
    assignments = {
        "agent-1": [hidden_id, visible_id],
        "agent-2": [hidden_id],
        "agent-3": [visible_id],
    }
    snapshot = extension_contribution_registry.snapshot()
    try:
        register_catalog_exposure_policy("test.catalog", hidden_artifacts={"hidden_artifact"})

        projected = await exposed_artifact_assignment_ids_by_agent(_Database(session), assignments)
    finally:
        extension_contribution_registry.restore(snapshot)

    assert projected == {
        "agent-1": [visible_id],
        "agent-2": [],
        "agent-3": [visible_id],
    }
    assert session.execute_count == 1
    assert session.parameters == {"artifact_ids": [hidden_id, visible_id]}
