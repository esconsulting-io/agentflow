"""Unit tests for the shared default-guardrail seeding helper."""

from __future__ import annotations

import pytest

from framework.guardrails.constants import (
    ADHERENCE_GUARDRAIL_ID,
    MAXIMUM_RESPONSE_LENGTH_GUARDRAIL_ID,
    PII_GUARDRAIL_ID,
    ROOST_OPEN_SAFETY_GUARDRAIL_ID,
)
from framework.guardrails.definition import guardrail_id_for
from framework.guardrails.seeding import seed_default_guardrails_for_agent

pytestmark = [pytest.mark.unit, pytest.mark.fast]


_ALL_BUILTINS = {
    guardrail_id_for(slug)
    for slug in (
        PII_GUARDRAIL_ID,
        ADHERENCE_GUARDRAIL_ID,
        ROOST_OPEN_SAFETY_GUARDRAIL_ID,
        MAXIMUM_RESPONSE_LENGTH_GUARDRAIL_ID,
    )
}
_DEFAULT_BUILTINS = _ALL_BUILTINS - {guardrail_id_for(MAXIMUM_RESPONSE_LENGTH_GUARDRAIL_ID)}


class _FakeSession:
    """Marker session object threaded through to the in-session assign method."""


class _SeedDB:
    def __init__(self) -> None:
        # (session, agent_id, guardrail_id, is_active, assignment_source)
        self.assignments: list[tuple[object, str, str, bool, str]] = []

    async def assign_guardrail_if_absent_in_session(
        self,
        session: object,
        agent_id: str,
        guardrail_id: str,
        *,
        is_active: bool = True,
        assignment_source: str = "system_default",
    ) -> None:
        self.assignments.append((session, agent_id, guardrail_id, is_active, assignment_source))

    def active_ids(self) -> set[str]:
        return {gid for _s, _a, gid, active, _src in self.assignments if active}

    def inactive_ids(self) -> set[str]:
        return {gid for _s, _a, gid, active, _src in self.assignments if not active}


@pytest.mark.asyncio
async def test_seed_default_guardrails_binds_assigned_by_default_builtins_as_system_default() -> None:
    db = _SeedDB()
    session = _FakeSession()

    count = await seed_default_guardrails_for_agent(db, "agent-x", session=session)

    assert count == 3
    # The default (bootstrap) path writes each default-assigned built-in as active and writes NO
    # inactive row — so it never disturbs an existing opt-out on reseed.
    assert db.active_ids() == _DEFAULT_BUILTINS
    assert db.inactive_ids() == set()
    assert all(agent_id == "agent-x" for _s, agent_id, _g, _active, _src in db.assignments)
    assert all(used_session is session for used_session, _a, _g, _active, _src in db.assignments)
    assert all(src == "system_default" for _s, _a, _g, _active, src in db.assignments)


@pytest.mark.asyncio
async def test_seed_default_guardrails_selection_activates_subset_and_opts_out_rest() -> None:
    db = _SeedDB()
    session = _FakeSession()
    selected = [guardrail_id_for(PII_GUARDRAIL_ID)]

    count = await seed_default_guardrails_for_agent(db, "agent-x", session=session, guardrail_ids=selected)

    # An explicit selection activates EXACTLY those ids; every other built-in gets
    # a durable inactive opt-out row (assignment_source='user'), the same shape a
    # detach leaves — so bootstrap's ON CONFLICT DO NOTHING can't re-activate it.
    assert count == 1
    assert db.active_ids() == {guardrail_id_for(PII_GUARDRAIL_ID)}
    assert db.inactive_ids() == _ALL_BUILTINS - {guardrail_id_for(PII_GUARDRAIL_ID)}
    opt_out_sources = {src for _s, _a, _g, active, src in db.assignments if not active}
    assert opt_out_sources == {"user"}


@pytest.mark.asyncio
async def test_seed_default_guardrails_empty_selection_opts_out_every_builtin() -> None:
    db = _SeedDB()
    session = _FakeSession()

    # An explicit empty selection activates nothing but still writes a durable
    # inactive opt-out row for every built-in, so none can be backfilled active.
    count = await seed_default_guardrails_for_agent(db, "agent-x", session=session, guardrail_ids=[])

    assert count == 0
    assert db.active_ids() == set()
    assert db.inactive_ids() == _ALL_BUILTINS
