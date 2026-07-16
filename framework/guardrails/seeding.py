"""Seed an agent's default guardrail bindings.

Prompt guardrails run for a conversation regardless of which agent is its root,
so every agent binds to all code-declared guardrails by default. Tenant
bootstrap seeds this for every existing agent; agent creation must seed it for
the new agent too, or a freshly created agent would chat with zero guardrails
until the next bootstrap. Both paths call :func:`seed_default_guardrails_for_agent`
so there is one seeding rule.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from framework.guardrails.definitions import load_guardrail_definitions


async def seed_default_guardrails_for_agent(db: Any, agent_id: str, *, session: AsyncSession) -> int:
    """Bind every code-declared guardrail to ``agent_id`` as a system default.

    Participates in the caller's ``session`` and never commits — the caller owns
    the transaction boundary. Agent creation seeds guardrails on the same
    transaction that inserts the agent row (after a ``flush`` satisfies the
    ``agent_guardrails.agent_id`` foreign key), so a seeding failure rolls the
    agent back instead of leaving it persisted with zero bindings. Tenant
    bootstrap passes its own session and commits at its boundary. Idempotent via
    ``ON CONFLICT DO NOTHING``. Returns the number of guardrail definitions seeded.
    """
    definitions = load_guardrail_definitions()
    for definition in definitions:
        await db.assign_guardrail_if_absent_in_session(session, agent_id, definition.id)
    return len(definitions)
