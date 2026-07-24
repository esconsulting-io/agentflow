from __future__ import annotations

from types import SimpleNamespace

import pytest

from framework.database._agent_catalog_mixin import _AgentCatalogMixin

pytestmark = [pytest.mark.unit, pytest.mark.fast]


class _Session:
    def __init__(self) -> None:
        self.statements: list[str] = []
        self.parameters: list[dict[str, object]] = []
        self.commits = 0

    async def __aenter__(self) -> _Session:
        return self

    async def __aexit__(self, *_args: object) -> None:
        return None

    async def execute(
        self,
        statement: object,
        parameters: dict[str, object],
    ) -> SimpleNamespace:
        self.statements.append(str(statement))
        self.parameters.append(parameters)
        return SimpleNamespace(rowcount=1)

    async def commit(self) -> None:
        self.commits += 1


class _DB(_AgentCatalogMixin):
    def __init__(self) -> None:
        self.session = _Session()

    def async_session_factory(self) -> _Session:
        return self.session


@pytest.mark.asyncio
async def test_assignment_keeps_legacy_enabled_gate_aligned() -> None:
    db = _DB()

    assert await db.assign_guardrail("agent-1", "00000000-0000-0000-0000-000000000001")

    assert len(db.session.statements) == 2
    assert "INSERT INTO agent_guardrails" in db.session.statements[0]
    assert "is_active = true" in db.session.statements[0]
    assert "UPDATE guardrails SET enabled = true" in db.session.statements[1]
    assert db.session.parameters[0]["assignment_source"] == "user"
    assert db.session.commits == 1
