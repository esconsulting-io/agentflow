"""Real-Postgres contracts for the single-row-per-term ``Shorthand:`` memory invariant."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterator
import json
import os
from types import SimpleNamespace

import pytest
import sqlalchemy as sa

from agentflow_core.bundled.tools.memory import memory_tools
from agentflow_core.context.tool_context import clear_context
from agentflow_core.database.base import ShorthandMemoryError
from agentflow_core.database.connection import get_database
from agentflow_core.exceptions import ToolError
from agentflow_core.memory import memory_service, sleep_time
from agentflow_core.memory.memory_service import MemoryOperation, format_memory_timestamp
from agentflow_core.memory.prompt_memory import MemoryScopePartition
from agentflow_core.tools.runtime_context import build_tool_runtime_context
from agentflow_core.utils.service_registry import ServiceRegistry
from tests.fixtures.principals import canonical_test_user_id, set_full_context_fixture
from tests.utils.real_data_factory import RealTestDataFactory

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.asyncio]

ACTIVE_AGENT = "agent-active"


@pytest.fixture
def bound_user(requires_database: str) -> Iterator[str]:
    user_id = canonical_test_user_id(RealTestDataFactory.create_unique_id("shorthand-invariant"))
    set_full_context_fixture(bearer_token=None, tenant_id=os.environ["TENANT"], user_id=user_id, agent_id=ACTIVE_AGENT)
    try:
        yield user_id
    finally:
        clear_context()


@pytest.fixture
async def user_id(bound_user: str) -> AsyncIterator[str]:
    try:
        yield bound_user
    finally:
        db = await get_database()
        async with db.async_session_factory() as session:
            await session.execute(sa.text("DELETE FROM memories WHERE owner_user_id = :owner"), {"owner": bound_user})
            await session.commit()


async def _active_contents(user_id: str) -> list[tuple[str, str]]:
    rows = await memory_service.list_core_memories(user_id)
    return sorted((row.id, row.content) for row in rows)


async def test_overlapping_add_is_rejected_with_the_existing_id(user_id: str) -> None:
    """Fails if save_memory can add a second row for an already-defined term."""
    existing = (
        await memory_service.create_memory(user_id, "Shorthand: PSR = Pipeline Status Report (weekly)", "core")
    ).memory

    with pytest.raises(ToolError, match=f"shorthand for 'psr' already exists as id={existing.id}; pass memory_id"):
        await memory_tools.save_memory(
            "Shorthand: PSR = Partner Success Review (monthly)",
            runtime=build_tool_runtime_context(call_id="call_shorthand_add"),
        )

    assert await _active_contents(user_id) == [(existing.id, "Shorthand: PSR = Pipeline Status Report (weekly)")]


async def test_alias_overlap_is_rejected_and_a_different_term_is_allowed(user_id: str) -> None:
    """Fails if an alias already owned by another row is accepted, or if unrelated terms are blocked."""
    todd = (
        await memory_service.create_memory(user_id, "Shorthand: Todd, T = Todd Martinez (Finance lead)", "core")
    ).memory

    with pytest.raises(ShorthandMemoryError, match=f"shorthand for 't' already exists as id={todd.id}"):
        await memory_service.create_memory(user_id, "Shorthand: T = Tina Park (Design)", "core")
    other = (
        await memory_service.create_memory(user_id, "Shorthand: QBX = Quarterly Board Exhibit (deck)", "core")
    ).memory
    agent_scoped = (
        await memory_service.create_memory(
            user_id, "Shorthand: T = Tina Park (Design)", "core", scope="agent", agent_id=ACTIVE_AGENT
        )
    ).memory

    assert {content for _id, content in await _active_contents(user_id)} == {
        "Shorthand: Todd, T = Todd Martinez (Finance lead)",
        "Shorthand: QBX = Quarterly Board Exhibit (deck)",
    }
    assert other.id != todd.id
    assert agent_scoped.scope == "agent"


async def test_new_alias_row_with_an_existing_meaning_is_rejected(user_id: str) -> None:
    """Fails if an alias is stored as a second row for a meaning another row already defines."""
    todd = (
        await memory_service.create_memory(user_id, "Shorthand: Todd = Todd Martinez (Finance lead)", "core")
    ).memory

    with pytest.raises(ShorthandMemoryError, match=f"with this meaning already exists as id={todd.id}"):
        await memory_service.create_memory(user_id, "Shorthand: T = Todd Martinez (Finance lead).", "core")

    assert await _active_contents(user_id) == [(todd.id, "Shorthand: Todd = Todd Martinez (Finance lead)")]


async def test_update_into_another_rows_term_is_rejected(user_id: str) -> None:
    """Fails if rewriting one row can claim a term another active row already defines."""
    psr = (
        await memory_service.create_memory(user_id, "Shorthand: PSR = Pipeline Status Report (weekly)", "core")
    ).memory
    rdx = (
        await memory_service.create_memory(user_id, "Shorthand: RDX = Revenue Desk Exchange (weekly)", "core")
    ).memory

    with pytest.raises(ShorthandMemoryError, match=f"shorthand for 'psr' already exists as id={psr.id}"):
        await memory_service.apply_memory_operations(
            user_id,
            [
                MemoryOperation(
                    action="update",
                    id=rdx.id,
                    expected_updated_at=rdx.updated_at,
                    content="Shorthand: RDX, PSR = Revenue Desk Exchange",
                )
            ],
        )

    assert await _active_contents(user_id) == sorted(
        [
            (psr.id, "Shorthand: PSR = Pipeline Status Report (weekly)"),
            (rdx.id, "Shorthand: RDX = Revenue Desk Exchange (weekly)"),
        ]
    )


async def test_parallel_add_and_update_leave_exactly_one_row(user_id: str) -> None:
    """Fails if a parallel add racing an in-place update leaves two rows for the same term."""
    existing = (
        await memory_service.create_memory(user_id, "Shorthand: PSR = Pipeline Status Report (weekly)", "core")
    ).memory
    corrected = "Shorthand: PSR = Partner Success Review (monthly partner deck)"

    await asyncio.gather(
        memory_tools.save_memory(
            "Shorthand: PSR = Partner Success Review (monthly)",
            runtime=build_tool_runtime_context(call_id="call_parallel_add"),
        ),
        memory_tools.save_memory(
            corrected,
            memory_id=existing.id,
            expected_updated_at=format_memory_timestamp(existing.updated_at),
            runtime=build_tool_runtime_context(call_id="call_parallel_update"),
        ),
        return_exceptions=True,
    )

    assert await _active_contents(user_id) == [(existing.id, corrected)]


async def test_maintainer_drops_only_the_conflicting_operation(user_id: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails if one duplicate shorthand add makes the maintainer discard unrelated valid operations."""
    await memory_service.create_memory(user_id, "Shorthand: PSR = Pipeline Status Report (weekly)", "core")
    payload = {
        "operations": [
            {
                "action": "add",
                "memory_number": None,
                "scope": "user",
                "agent_id": None,
                "kind": "core",
                "content": "Shorthand: PSR = Partner Success Review (monthly)",
                "valid_until": None,
                "set_valid_until": False,
            },
            {
                "action": "add",
                "memory_number": None,
                "scope": "user",
                "agent_id": None,
                "kind": "core",
                "content": "Prefers bullet-point summaries",
                "valid_until": None,
                "set_valid_until": False,
            },
        ]
    }

    class ProviderResponse:
        async def create_chat_completion(self, **_kwargs: object) -> SimpleNamespace:
            return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(payload)))])

    monkeypatch.setitem(ServiceRegistry._services, "llm_service", ProviderResponse())
    outcomes: list[tuple[str, dict[str, object]]] = []

    await sleep_time._run_sleep_time_creation(
        conversation_id=RealTestDataFactory.create_unique_id("conv"),
        user_id=user_id,
        outcome=lambda name, **fields: outcomes.append((name, fields)),
        prompt="review",
        current_memories=[],
        active_agent_id=None,
        on_provider_dispatch=lambda: None,
        partition=MemoryScopePartition(None),
    )

    assert [(name, fields.get("rows")) for name, fields in outcomes] == [("updated", 1)]
    assert {content for _id, content in await _active_contents(user_id)} == {
        "Shorthand: PSR = Pipeline Status Report (weekly)",
        "Prefers bullet-point summaries",
    }
