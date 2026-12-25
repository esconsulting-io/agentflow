"""Integration contract for the ``forget_memory`` tool executed through ``Tool.run`` (see ``memory_wiki_harness``)."""

from __future__ import annotations

import json

import pytest

from agentflow_core.bundled.tools.memory.memory_tools import forget_memory, recall_memory
from tests.integration.tools.memory_wiki_harness import Tenant, error_summary, tool_error, tool_result
from tests.utils.real_data_factory import RealTestDataFactory

pytestmark = [
    pytest.mark.integration,
    pytest.mark.database,
    pytest.mark.asyncio(loop_scope="module"),
]


def _not_found(memory_id: str) -> tuple[str, str, bool]:
    return (
        "MEMORY_NOT_FOUND",
        f"Memory not found: {memory_id}. It may already be forgotten or belong to another agent; call recall_memory "
        "for a current id.",
        False,
    )


async def _recalled_ids(tenant: Tenant, *, agent_id: str | None = None) -> list[str]:
    envelope = json.loads(tool_result(await tenant.run(recall_memory, {"query": ""}, agent_id=agent_id)))
    return [memory["id"] for memory in envelope["memories"]]


async def _stored_ids(tenant: Tenant) -> set[str]:
    rows = await tenant.sql("SELECT id::text AS id FROM memories WHERE content_embedding IS NOT NULL OR kind = 'core'")
    return {row["id"] for row in rows}


async def test_forget_deletes_the_row_and_its_embedding_and_echoes_the_memory(tenant: Tenant) -> None:
    """Fails when forgetting leaves the named row's content or embedding stored, touches another row, still recalls
    it, or omits the forgotten memory from the result the agent needs to save it again."""
    content = "User lives in Lisbon. " * 20
    lisbon = await tenant.seed_memory(content.strip())
    tea = await tenant.seed_memory("User prefers green tea.")
    assert await _stored_ids(tenant) == {lisbon, tea}

    result = tool_result(await tenant.run(forget_memory, {"memory_id": lisbon}))

    assert result == f"Memory forgotten. id={lisbon} kind=archival scope=user content={content.strip()[:300]}"
    assert await tenant.sql("SELECT id FROM memories WHERE id = CAST(:id AS uuid)", {"id": lisbon}) == []
    assert await _stored_ids(tenant) == {tea}
    assert await _recalled_ids(tenant) == [tea]

    again = tool_error(await tenant.run(forget_memory, {"memory_id": lisbon}))
    assert error_summary(again) == _not_found(lisbon)


async def test_forget_agent_scope_core_removes_it_from_this_agent(tenant: Tenant) -> None:
    """Fails when the running agent cannot forget its own agent-scope core memory."""
    agent_id = RealTestDataFactory.create_unique_id("forget-agent")
    memory_id = await tenant.seed_memory("Answer in bullet points.", kind="core", scope="agent", agent_id=agent_id)

    result = tool_result(await tenant.run(forget_memory, {"memory_id": memory_id}, agent_id=agent_id))

    assert result == f"Memory forgotten. id={memory_id} kind=core scope=agent content=Answer in bullet points."
    assert await _recalled_ids(tenant, agent_id=agent_id) == []


async def test_other_owners_rows_are_not_found_and_untouched(tenant: Tenant) -> None:
    """Fails when forget_memory deletes, or reveals, another user's, another agent's, or another partition's memory,
    or acts for the ambient user instead of the runtime user."""
    agent_id = RealTestDataFactory.create_unique_id("forget-agent")
    other_agent_id = RealTestDataFactory.create_unique_id("forget-other-agent")
    targets = [
        await tenant.seed_memory("Another user's fact.", owner=tenant.other_user_id),
        await tenant.seed_memory("Another agent's note.", scope="agent", agent_id=other_agent_id),
        await tenant.seed_memory("Another partition's fact.", partition="external:account:other"),
    ]

    for memory_id in targets:
        error = tool_error(await tenant.run(forget_memory, {"memory_id": memory_id}, agent_id=agent_id))
        assert error_summary(error) == _not_found(memory_id)
        assert (await tenant.memory_row(memory_id))["id"] == memory_id

    other_users_row = targets[0]
    as_runtime_user = tool_error(
        await tenant.run(forget_memory, {"memory_id": other_users_row}, ambient_user_id=tenant.other_user_id)
    )
    assert error_summary(as_runtime_user) == _not_found(other_users_row)
    assert (await tenant.memory_row(other_users_row))["id"] == other_users_row


async def test_malformed_ids_and_storage_failures_are_typed(tenant: Tenant) -> None:
    """Fails when a malformed id reaches the database or a database failure leaks driver text or reads as success."""
    memory_id = await tenant.seed_memory("User prefers metric units.")

    for malformed, reason in (("not-a-uuid", "a malformed memory id"), (memory_id.upper(), "a malformed memory id")):
        error = tool_error(await tenant.run(forget_memory, {"memory_id": malformed}))
        assert error_summary(error) == ("VALIDATION_ERROR", f"forget_memory received {reason}", False)
    assert (await tenant.memory_row(memory_id))["id"] == memory_id

    await tenant.sql("ALTER TABLE memories RENAME TO memories_unavailable")
    storage = tool_error(await tenant.run(forget_memory, {"memory_id": memory_id}))
    await tenant.sql("ALTER TABLE memories_unavailable RENAME TO memories")

    assert error_summary(storage) == (
        "STORAGE_UNAVAILABLE",
        "Memory could not be forgotten because of a database error; do not retry in this turn.",
        False,
    )
    assert "SELECT" not in json.dumps(storage)
    assert (await tenant.memory_row(memory_id))["id"] == memory_id
