"""Bootstrap-level tests for guardrail catalog + junction convergence."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from framework.bootstrap.tenant_bootstrap import _sync_guardrail_catalog
from framework.guardrails.constants import (
    ADHERENCE_GUARDRAIL_ID,
    MAXIMUM_RESPONSE_LENGTH_GUARDRAIL_ID,
    PII_GUARDRAIL_ID,
    ROOST_OPEN_SAFETY_GUARDRAIL_ID,
)
from framework.guardrails.definition import guardrail_id_for

pytestmark = pytest.mark.unit


class _AgentRowsSession:
    def __init__(self, agent_rows: list[SimpleNamespace]) -> None:
        self._agent_rows = agent_rows
        self.commits = 0

    async def __aenter__(self) -> _AgentRowsSession:
        return self

    async def __aexit__(self, *_args: object) -> None:
        return None

    async def execute(self, *_args: object, **_kwargs: object) -> SimpleNamespace:
        return SimpleNamespace(fetchall=lambda: self._agent_rows)

    async def commit(self) -> None:
        self.commits += 1


class _FakeBootstrapDB:
    def __init__(self, agent_rows: list[SimpleNamespace]) -> None:
        self._agent_rows = agent_rows
        self.upserts: list[dict[str, Any]] = []
        self.assignments: list[tuple[str, str]] = []
        self.sessions: list[_AgentRowsSession] = []

    def async_session_factory(self) -> _AgentRowsSession:
        session = _AgentRowsSession(self._agent_rows)
        self.sessions.append(session)
        return session

    async def upsert_db_guardrail(self, **kwargs: Any) -> dict[str, Any]:
        self.upserts.append(kwargs)
        return kwargs

    async def assign_guardrail_if_absent_in_session(
        self, session: _AgentRowsSession, agent_id: str, guardrail_id: str
    ) -> None:
        self.assignments.append((agent_id, guardrail_id))


@pytest.mark.asyncio
async def test_sync_guardrail_catalog_upserts_all_and_seeds_every_agent(monkeypatch) -> None:
    # No tenant set → _assert_tenant_scoped_database is a no-op.
    monkeypatch.setattr("framework.database.connection.get_current_tenant", lambda: None)

    agent_rows = [
        SimpleNamespace(name="MainAgent", id="agent-main"),
        SimpleNamespace(name="ResearchAgent", id="agent-research"),
    ]
    db = _FakeBootstrapDB(agent_rows)

    synced = await _sync_guardrail_catalog(db)

    assert synced == 4
    upserted_slugs = {u["slug"] for u in db.upserts}
    expected_slugs = {
        PII_GUARDRAIL_ID,
        ADHERENCE_GUARDRAIL_ID,
        ROOST_OPEN_SAFETY_GUARDRAIL_ID,
        MAXIMUM_RESPONSE_LENGTH_GUARDRAIL_ID,
    }
    assert upserted_slugs == expected_slugs
    # Each upsert carries deterministic id + defaults copied from the registry.
    for upsert in db.upserts:
        assert upsert["id"] == guardrail_id_for(upsert["slug"])
        if upsert["evaluator_type"] == "llm":
            assert upsert["default_model"] in upsert["allowed_models"]
        else:
            assert upsert["default_model"] is None
            assert upsert["allowed_models"] == ()

    default_slugs = expected_slugs - {MAXIMUM_RESPONSE_LENGTH_GUARDRAIL_ID}
    # agent=None binds the three default-enabled guardrails to each active agent.
    assert len(db.assignments) == 6
    assert set(db.assignments) == {
        (agent_id, guardrail_id_for(slug)) for agent_id in ("agent-main", "agent-research") for slug in default_slugs
    }
    # Seeding runs in its own session and commits once at the bootstrap boundary.
    assert sum(session.commits for session in db.sessions) == 1
