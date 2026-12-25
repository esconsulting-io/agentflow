"""Real-Postgres contracts for save_memory rewriting an existing row through memory_id + expected_updated_at."""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass
import os
from typing import Literal

import pytest
import sqlalchemy as sa

from agentflow_core.bundled.tools.memory import memory_tools
from agentflow_core.context.tool_context import clear_context
from agentflow_core.database.connection import get_database
from agentflow_core.exceptions import ToolError
from agentflow_core.memory import memory_service
from agentflow_core.memory.memory_service import Scope, format_memory_timestamp
from agentflow_core.tools.runtime_context import build_tool_runtime_context
from tests.fixtures.principals import canonical_test_user_id, set_full_context_fixture
from tests.utils.real_data_factory import RealTestDataFactory

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.asyncio]

ACTIVE_AGENT = "agent-active"
OTHER_AGENT = "agent-other"


@dataclass(frozen=True)
class SaveMemoryCase:
    user_id: str


@pytest.fixture
def bound_user(requires_database: str) -> Iterator[SaveMemoryCase]:
    user_id = canonical_test_user_id(RealTestDataFactory.create_unique_id("save-memory-update"))
    set_full_context_fixture(bearer_token=None, tenant_id=os.environ["TENANT"], user_id=user_id, agent_id=ACTIVE_AGENT)
    try:
        yield SaveMemoryCase(user_id=user_id)
    finally:
        clear_context()


@pytest.fixture
async def memory_case(bound_user: SaveMemoryCase) -> AsyncIterator[SaveMemoryCase]:
    try:
        yield bound_user
    finally:
        db = await get_database()
        async with db.async_session_factory() as session:
            await session.execute(
                sa.text("DELETE FROM memories WHERE owner_user_id = :owner"), {"owner": bound_user.user_id}
            )
            await session.commit()


async def _save(content: str, **kwargs) -> str:
    return await memory_tools.save_memory(
        content, **kwargs, runtime=build_tool_runtime_context(call_id="call_save_memory_update")
    )


async def _active_core(user_id: str, *, scope: Scope = "user", agent_id: str | None = None) -> list[tuple[str, str]]:
    rows = await memory_service.list_core_memories(user_id, scope=scope, agent_id=agent_id)
    return [(row.id, row.content) for row in rows]


async def test_memory_id_rewrites_the_existing_row_in_place(memory_case: SaveMemoryCase) -> None:
    """Fails if an update adds a second row, changes the id, or leaves the old content active."""
    existing = (
        await memory_service.create_memory(memory_case.user_id, "Shorthand: ABC = Alpha Beta Chart", "core")
    ).memory

    result = await _save(
        "Shorthand: ABC, AB = Alpha Beta Chart (weekly)",
        memory_id=existing.id,
        expected_updated_at=format_memory_timestamp(existing.updated_at),
    )

    assert result == f"Memory saved. id={existing.id}\nContent: Shorthand: ABC, AB = Alpha Beta Chart (weekly)"
    assert await _active_core(memory_case.user_id) == [(existing.id, "Shorthand: ABC, AB = Alpha Beta Chart (weekly)")]


async def test_memory_id_cannot_rewrite_another_agents_row(memory_case: SaveMemoryCase) -> None:
    """Fails if the active agent can rewrite another agent's agent-scope memory."""
    other = (
        await memory_service.create_memory(
            memory_case.user_id, "Other agent convention", "core", scope="agent", agent_id=OTHER_AGENT
        )
    ).memory

    with pytest.raises(ToolError, match="Memory not found: "):
        await _save("Hijacked", memory_id=other.id, expected_updated_at=format_memory_timestamp(other.updated_at))
    scopes: tuple[Literal["agent", "user"], ...] = ("agent", "user")
    for scope in scopes:
        with pytest.raises(ToolError, match="omit kind and scope"):
            await _save(
                "Hijacked",
                scope=scope,
                memory_id=other.id,
                expected_updated_at=format_memory_timestamp(other.updated_at),
            )

    assert await _active_core(memory_case.user_id, scope="agent", agent_id=OTHER_AGENT) == [
        (other.id, "Other agent convention")
    ]


async def test_unknown_memory_id_is_rejected_without_writing(memory_case: SaveMemoryCase) -> None:
    """Fails if an unknown memory_id silently creates a row instead of raising."""
    missing_id = "00000000-0000-4000-8000-00000000abcd"

    with pytest.raises(ToolError, match="Memory not found: "):
        await _save("Shorthand: XYZ = Something", memory_id=missing_id, expected_updated_at="2026-01-01T00:00:00Z")

    assert await memory_service.list_memories(memory_case.user_id) == []


async def test_memory_id_update_still_enforces_the_core_budget(memory_case: SaveMemoryCase) -> None:
    """Fails if rewriting a core row in place can grow user core memory past the budget."""
    for index in range(6):
        await memory_service.create_memory(memory_case.user_id, f"Fact {index}:" + " note" * 780, "core")
    target = (
        await memory_service.create_memory(memory_case.user_id, "Shorthand: ABC = Alpha Beta Chart", "core")
    ).memory

    with pytest.raises(ToolError, match="user core memory budget"):
        await _save(
            "Shorthand: ABC =" + " chart" * 650,
            memory_id=target.id,
            expected_updated_at=format_memory_timestamp(target.updated_at),
        )

    contents = dict(await _active_core(memory_case.user_id))
    assert contents[target.id] == "Shorthand: ABC = Alpha Beta Chart"
