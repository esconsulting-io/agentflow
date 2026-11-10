"""Seed the code-declared or explicitly selected guardrails for an agent."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from framework.guardrails.definitions import load_guardrail_definitions
from framework.tools.assignment import USER_ASSIGNMENT_SOURCE


async def seed_default_guardrails_for_agent(
    db: Any,
    agent_id: str,
    *,
    session: AsyncSession,
    guardrail_ids: Sequence[str] | None = None,
) -> int:
    """Bind catalog guardrails to ``agent_id`` and return the number of active bindings seeded.

    ``guardrail_ids`` selects which catalog guardrail UUIDs to bind:

    - ``None`` binds the code-declared built-ins with ``assigned_by_default=True`` as active. Tenant bootstrap and
      agent creation without a selection both take this branch, so a created agent carries the same bindings a
      bootstrap-seeded agent has. It never writes an inactive row, so existing opt-outs stay untouched.
    - A list binds exactly those catalog UUIDs as active and writes an inactive ``user`` opt-out row for every other
      built-in. The bootstrap reseed inserts with ``ON CONFLICT DO NOTHING``, so the opt-out row keeps a deselected
      built-in unassigned across later bootstraps. An empty list opts out of every built-in.

    Runs in the caller's ``session`` and never commits; agent creation seeds on the transaction that inserts the agent
    row, so a seeding failure rolls the agent back. Idempotent via ``ON CONFLICT DO NOTHING``.
    """
    if guardrail_ids is None:
        default_definitions = tuple(
            definition for definition in load_guardrail_definitions() if definition.assigned_by_default
        )
        for definition in default_definitions:
            await db.assign_guardrail_if_absent_in_session(session, agent_id, definition.id)
        return len(default_definitions)

    selected = set(guardrail_ids)
    await db.validate_guardrail_assignments_in_session(session, agent_id, list(guardrail_ids))
    for guardrail_id in guardrail_ids:
        await db.assign_guardrail_if_absent_in_session(session, agent_id, guardrail_id)
    for definition in load_guardrail_definitions():
        if definition.id not in selected:
            await db.assign_guardrail_if_absent_in_session(
                session,
                agent_id,
                definition.id,
                is_active=False,
                assignment_source=USER_ASSIGNMENT_SOURCE,
            )
    return len(guardrail_ids)
