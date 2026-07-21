"""Integration tests for bounded sleep-time consolidation (G6) and write-time
archival dedup (G7).

These exercise the real write + embedding + pgvector path end to end: archival
writes embed synchronously, candidate selection and dedup run cosine queries
against a live PostgreSQL/pgvector database. They call the real embedder, so they
need a configured embedding provider (``real_api``) plus ``DATABASE_URL`` +
``TENANT``.

Run with, e.g.::

    DATABASE_URL=postgresql+asyncpg://... TENANT=syncly OPENAI_API_KEY=... \\
        uv run pytest tests/integration/test_memory_consolidation.py -m real_api
"""

import os
import uuid

import pytest

from framework.context.tool_context import set_tenant_context
from framework.database.base import MemoryMutationData
from framework.database.connection import get_current_tenant, get_database, set_current_tenant
from framework.memory import sleep_time
from framework.memory.memory_service import (
    MemoryOperation,
    apply_memory_operations,
    count_memories,
    create_memory,
    delete_memory,
)

pytestmark = [
    pytest.mark.integration,
    pytest.mark.real_api,
    pytest.mark.slow,
    pytest.mark.skipif(
        not (os.getenv("DATABASE_URL") and os.getenv("TENANT")),
        reason="DATABASE_URL or TENANT not set",
    ),
]


@pytest.fixture(autouse=True)
def _tenant_context():
    """Scope the DB to the configured tenant and expose it to the embedder."""
    tenant = os.getenv("TENANT")
    previous = get_current_tenant()
    set_current_tenant(tenant)
    set_tenant_context(tenant)
    try:
        yield
    finally:
        set_current_tenant(previous)


def _user() -> str:
    return f"consolidation-test-{uuid.uuid4().hex[:12]}"


def _agent() -> str:
    return f"agent-{uuid.uuid4().hex[:8]}"


# Distinct facts about one account (topic X): each is a separate attribute, so
# they stay below the dedup floor (won't collapse) yet all sit near an
# Acme-centric conversation.
_ACME_FACTS = [
    "Acme Corp's renewal is owned by VP of Finance Dana Liu.",
    "Acme Corp negotiated net-60 payment terms last quarter.",
    "Acme Corp's primary procurement contact is Sam Ortega.",
    "Acme Corp begins its EMEA region expansion in Q3 2026.",
    "Acme Corp's annual contract value is 1.2 million dollars.",
    "Acme Corp is invoiced through their Frankfurt legal entity.",
    "Acme Corp's security review must be renewed every January.",
    "Acme Corp runs its quarterly business review on the first Monday.",
]

# Unrelated facts (topic Y): a different domain entirely, so they rank far below
# the Acme facts for an Acme conversation.
_UNRELATED_FACTS = [
    "The office ferns on floor 3 need watering every Tuesday.",
    "The espresso machine only takes oat-milk pods now.",
    "Friday lunch is catered by the Thai place down the street.",
    "The fire drill is scheduled for the last week of the month.",
    "Visitor badges are picked up from the lobby security desk.",
    "The standing desks were replaced with the new motorized model.",
]

_ACME_CONVERSATION = (
    "Let's review the Acme Corp account: who owns the renewal, the payment "
    "terms, the procurement contact, the contract value, and the EMEA expansion."
)


# --- G7: write-time semantic dedup on archival adds ---------------------------


@pytest.mark.asyncio
async def test_near_duplicate_archival_add_updates_existing_row():
    user_id = _user()
    first = await create_memory(user_id, "Acme Corp renewal closes on 2026-09-30.", "archival")
    assert await count_memories(user_id, kind="archival") == 1

    # A near-identical restatement of the same fact must update in place, not
    # insert a second row.
    second = await create_memory(user_id, "The Acme Corp renewal closes 2026-09-30.", "archival")

    assert await count_memories(user_id, kind="archival") == 1
    assert second.id == first.id
    assert "2026-09-30" in second.content
    # The in-place update replaces content and bumps updated_at on the same row.
    assert second.content == "The Acme Corp renewal closes 2026-09-30."
    assert second.updated_at > first.updated_at


@pytest.mark.asyncio
async def test_distinct_archival_add_inserts_new_row():
    user_id = _user()
    await create_memory(user_id, "Acme Corp renewal closes on 2026-09-30.", "archival")

    # A genuinely distinct fact is well below the dedup floor → new row.
    await create_memory(user_id, "Globex prefers quarterly business reviews on Mondays.", "archival")

    assert await count_memories(user_id, kind="archival") == 2


@pytest.mark.asyncio
async def test_dedup_never_merges_across_scope_or_user():
    user_id = _user()
    agent_id = _agent()
    content = "Acme Corp renewal closes on 2026-09-30."

    user_row = await create_memory(user_id, content, "archival")
    # Identical content under agent scope must stay separate from the user row.
    agent_row = await create_memory(user_id, content, "archival", scope="agent", agent_id=agent_id)
    # Identical content under a different user must stay separate too.
    other_user = _user()
    other_row = await create_memory(other_user, content, "archival")

    assert agent_row.id != user_row.id
    assert other_row.id != user_row.id
    assert await count_memories(user_id, scope="user", kind="archival") == 1
    assert await count_memories(user_id, scope="agent", agent_id=agent_id, kind="archival") == 1
    assert await count_memories(other_user, scope="user", kind="archival") == 1


@pytest.mark.asyncio
async def test_dedup_redirect_to_deleted_row_falls_back_to_insert(monkeypatch):
    # The dedup probe and the write are separate transactions: if the probed
    # target is soft-deleted in between, the batch must insert the original add
    # rather than abort the whole consolidation cycle (which is non-retryable
    # once the creation count is bumped).
    user_id = _user()
    stale = await create_memory(user_id, "Acme Corp renewal closes on 2026-09-30.", "archival")
    assert await delete_memory(user_id, stale.id) is True
    assert await count_memories(user_id, kind="archival") == 0

    db = await get_database()

    async def _probe_returns_deleted(_user_id, probes):
        return {probes[0].operation_index: (stale.id, 0.99)}

    monkeypatch.setattr(db, "find_nearest_archival_batch", _probe_returns_deleted)

    results = await apply_memory_operations(
        user_id,
        [MemoryOperation(action="add", kind="archival", content="Acme renewal is set for 2026-09-30.")],
    )

    assert await count_memories(user_id, kind="archival") == 1
    assert len(results) == 1
    inserted = results[0]
    assert inserted.id != stale.id
    assert inserted.content == "Acme renewal is set for 2026-09-30."


@pytest.mark.asyncio
async def test_missing_nonredirect_update_target_still_aborts_batch():
    # An LLM-named update whose target vanished before the write is a real
    # invariant violation — only dedup-redirect targets fall back to insert.
    user_id = _user()
    db = await get_database()
    with pytest.raises(ValueError, match="memory operation target not found"):
        await db.apply_memory_operations(
            user_id,
            [
                MemoryMutationData(
                    action="update",
                    id=str(uuid.uuid4()),
                    scope="user",
                    kind="archival",
                    content="orphan update",
                    dedup_redirect=False,
                )
            ],
        )


# --- G6: bounded, embedding-aware consolidation candidates --------------------


@pytest.mark.asyncio
async def test_sleep_time_prompt_bounds_archival_and_keeps_all_core(monkeypatch):
    user_id = _user()
    monkeypatch.setattr(sleep_time, "ARCHIVAL_CANDIDATE_LIMIT", 5)

    core_contents = [
        "Prefers concise, bullet-point answers.",
        "Works on the Platform Reliability team.",
        "Lives in the US/Eastern timezone.",
    ]
    for content in core_contents:
        await create_memory(user_id, content, "core")
    for content in _ACME_FACTS + _UNRELATED_FACTS:
        await create_memory(user_id, content, "archival")

    # More archival rows than the cap, so the cap genuinely binds.
    assert await count_memories(user_id, kind="archival") > 5

    captured: dict[str, str] = {}

    async def _capture(*, prompt: str, **_kwargs):
        captured["prompt"] = prompt

    monkeypatch.setattr(sleep_time, "_run_sleep_time_creation", _capture)

    await sleep_time._create_user_only(
        conversation_id="conv-acme",
        user_id=user_id,
        conversation_text=_ACME_CONVERSATION,
        substantive_count=4,
        outcome=lambda *_a, **_k: None,
    )

    prompt = captured["prompt"]
    # Every core row is shown in full.
    for content in core_contents:
        assert content in prompt
    assert prompt.count("kind=core") == len(core_contents)
    # Archival is bounded to the cap and drawn from the nearest (Acme) rows.
    assert prompt.count("kind=archival") == 5
    assert "Acme" in prompt
    for content in _UNRELATED_FACTS:
        assert content not in prompt


@pytest.mark.asyncio
async def test_select_candidates_splits_user_and_agent_scope():
    user_id = _user()
    agent_id = _agent()
    await create_memory(user_id, "Acme Corp renewal is owned by VP of Finance.", "archival")
    await create_memory(
        user_id,
        "This agent should reply using the weekly digest template.",
        "archival",
        scope="agent",
        agent_id=agent_id,
    )

    conversation = "Discussing the Acme Corp renewal and the weekly digest template for this agent."
    user_candidates, agent_candidates = await sleep_time._select_archival_candidates(
        user_id, conversation, agent_id=agent_id
    )

    assert user_candidates and all(c.scope == "user" for c in user_candidates)
    assert agent_candidates and all(c.scope == "agent" and c.agent_id == agent_id for c in agent_candidates)
    assert any("Acme" in c.content for c in user_candidates)
    assert any("digest" in c.content for c in agent_candidates)


@pytest.mark.asyncio
async def test_empty_conversation_slice_yields_no_candidates():
    user_id = _user()
    await create_memory(user_id, "Acme Corp renewal is owned by VP of Finance.", "archival")

    user_candidates, agent_candidates = await sleep_time._select_archival_candidates(user_id, "   ", agent_id=None)

    assert user_candidates == []
    assert agent_candidates == []
