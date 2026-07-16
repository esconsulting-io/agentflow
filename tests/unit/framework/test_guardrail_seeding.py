"""Unit tests for the shared default-guardrail seeding helper."""

from __future__ import annotations

import pytest

from framework.guardrails.constants import (
    ADHERENCE_GUARDRAIL_ID,
    PII_GUARDRAIL_ID,
    ROOST_OPEN_SAFETY_GUARDRAIL_ID,
)
from framework.guardrails.definition import guardrail_id_for
from framework.guardrails.seeding import seed_default_guardrails_for_agent

pytestmark = [pytest.mark.unit, pytest.mark.fast]


class _FakeSession:
    """Marker session object threaded through to the in-session assign method."""


class _SeedDB:
    def __init__(self) -> None:
        self.assignments: list[tuple[object, str, str]] = []

    async def assign_guardrail_if_absent_in_session(self, session: object, agent_id: str, guardrail_id: str) -> None:
        self.assignments.append((session, agent_id, guardrail_id))


@pytest.mark.asyncio
async def test_seed_default_guardrails_binds_every_builtin_as_system_default() -> None:
    db = _SeedDB()
    session = _FakeSession()

    count = await seed_default_guardrails_for_agent(db, "agent-x", session=session)

    assert count == 3
    # Every binding is written on the caller's session (no self-opened session),
    # covering all three built-ins by their deterministic catalog ids.
    assert {(agent_id, guardrail_id) for _session, agent_id, guardrail_id in db.assignments} == {
        ("agent-x", guardrail_id_for(slug))
        for slug in (PII_GUARDRAIL_ID, ADHERENCE_GUARDRAIL_ID, ROOST_OPEN_SAFETY_GUARDRAIL_ID)
    }
    assert all(used_session is session for used_session, _agent, _guardrail in db.assignments)
