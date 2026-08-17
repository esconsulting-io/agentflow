"""System-agent default grants must bind to exactly the canonical rows.

A non-UUID agent id used to pass this boundary silently and crash the whole
tenant bootstrap later, as an asyncpg cast error deep inside the seeding
INSERT that never named the row to fix. ``agents.id`` is varchar and
bootstrap's system-agent upsert keys on name, so a stray slug-id row claiming
a system agent's name (toolkit import, fixture leftovers) is adopted as that
agent. Duplicate names are impossible (``uq_agents_name_ci``), so id shape is
the one corruption this lookup can meet.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from framework.bootstrap.tenant_bootstrap import _system_agent_ids_by_name

pytestmark = [pytest.mark.unit, pytest.mark.fast]

MAIN_AGENT_UUID = "314c9222-262c-4110-822f-f81e34b7859f"
RESEARCH_AGENT_UUID = "3f26857d-3c31-46ee-aabb-c48cc1738f95"


def _row(name: str, agent_id: str) -> SimpleNamespace:
    return SimpleNamespace(name=name, id=agent_id)


def test_healthy_rows_resolve_to_their_ids():
    resolved = _system_agent_ids_by_name(
        [_row("MainAgent", MAIN_AGENT_UUID), _row("ResearchAgent", RESEARCH_AGENT_UUID)]
    )

    assert resolved == {"MainAgent": MAIN_AGENT_UUID, "ResearchAgent": RESEARCH_AGENT_UUID}


def test_non_uuid_agent_id_is_refused_with_the_row_named():
    """The downstream INSERT casts agent ids to uuid, so a slug id used to
    surface as an asyncpg InvalidTextRepresentationError with no hint of which
    row to fix. Refuse it here, where the diagnostic can carry the answer."""
    with pytest.raises(RuntimeError) as excinfo:
        _system_agent_ids_by_name([_row("MainAgent", "itk-main-agent")])

    message = str(excinfo.value)
    assert "itk-main-agent" in message
    assert "MainAgent" in message
