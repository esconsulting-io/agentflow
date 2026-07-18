"""Seed an agent's default guardrail bindings.

Prompt guardrails run for a conversation regardless of which agent is its root,
so every agent binds to all code-declared guardrails by default. Tenant
bootstrap seeds this for every existing agent; agent creation must seed it for
the new agent too, or a freshly created agent would chat with zero guardrails
until the next bootstrap. Both paths call :func:`seed_default_guardrails_for_agent`
so there is one seeding rule.
"""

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
    """Bind a set of catalog guardrails to ``agent_id`` as a system default.

    ``guardrail_ids`` selects which catalog guardrail UUIDs to bind:

    - ``None`` (no selection) binds the shipped default set — every code-declared
      built-in — as active. Tenant bootstrap and a create with no selection both
      take this branch, so a freshly created agent carries the same bindings a
      bootstrap-seeded agent has. All built-ins ship ``default_enabled=True`` and
      default to ``available_in_catalog=True``, so this set is exactly what the
      tenant guardrail picker shows pre-checked. This branch never writes an
      inactive row, so it leaves any existing opt-out untouched.
    - A provided list binds EXACTLY those catalog UUIDs as active (already
      validated as real, available catalog guardrails at the request boundary).
      Every built-in NOT in that list is a create-time deselection: it gets a
      durable ``is_active=false`` opt-out row, the same inactive-row shape the
      detach path (``DELETE /agents/{id}/guardrails/{gid}``) leaves behind. That
      opt-out is what makes deselection survive the next tenant bootstrap — its
      ``None``-path reseed inserts the same built-ins via ``ON CONFLICT DO
      NOTHING``, which preserves the inactive row instead of re-activating it.
      Without the opt-out row bootstrap would backfill an active binding and
      silently re-enable a guardrail the user removed at create. An empty list
      opts out of every built-in.

    Participates in the caller's ``session`` and never commits — the caller owns
    the transaction boundary. Agent creation seeds guardrails on the same
    transaction that inserts the agent row (after a ``flush`` satisfies the
    ``agent_guardrails.agent_id`` foreign key), so a seeding failure rolls the
    agent back instead of leaving it persisted with the wrong bindings. Tenant
    bootstrap passes its own session and commits at its boundary. Idempotent via
    ``ON CONFLICT DO NOTHING``. Returns the number of ACTIVE guardrail bindings
    seeded.
    """
    if guardrail_ids is None:
        for definition in load_guardrail_definitions():
            await db.assign_guardrail_if_absent_in_session(session, agent_id, definition.id)
        return len(load_guardrail_definitions())

    selected = set(guardrail_ids)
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
