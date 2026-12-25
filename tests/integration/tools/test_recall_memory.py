"""Integration contract for the ``recall_memory`` tool executed through ``Tool.run`` (see ``memory_wiki_harness``)."""

from __future__ import annotations

from datetime import datetime, timedelta
import json
from typing import Any

import pytest

from agentflow_core.bundled.tools.memory.memory_tools import recall_memory
from agentflow_core.memory_policy import MemoryPolicy
from tests.fixtures.retrieval_metrics import relevance_metrics
from tests.integration.tools.memory_wiki_harness import Tenant, error_summary, tool_error, tool_result
from tests.utils.real_data_factory import RealTestDataFactory

pytestmark = [
    pytest.mark.integration,
    pytest.mark.database,
    pytest.mark.asyncio(loop_scope="module"),
]

_ENVELOPE_KEYS = {"memories", "search", "truncated", "stored", "content_trust", "next_cursor"}


async def _recall(tenant: Tenant, query: str, *, cursor: str = "", **run_options: Any) -> dict[str, Any]:
    envelope = json.loads(
        tool_result(await tenant.run(recall_memory, {"query": query, "cursor": cursor}, **run_options))
    )
    assert set(envelope) == _ENVELOPE_KEYS
    assert envelope["content_trust"] == "stored_user_data"
    return envelope


def _contents(envelope: dict[str, Any]) -> list[str]:
    return [memory["content"] for memory in envelope["memories"]]


async def _seed_world(tenant: Tenant) -> dict[str, str]:
    return {
        "blueheron": await tenant.seed_memory("Project BLUEHERON launches in March 2027 in Rotterdam."),
        "acme": await tenant.seed_memory("Acme renewal closes on September 30 with an 8% discount."),
        "kestrel": await tenant.seed_memory("Spare parts for the Heronfield rollout come from Kestrel Supply."),
        "metric": await tenant.seed_memory("User prefers metric units.", kind="core"),
        "name": await tenant.seed_memory("User's name is Dana Reyes.", kind="core"),
    }


async def test_query_returns_the_ranked_match_and_only_matching_core_rows(tenant: Tenant) -> None:
    """Fails when the best archival match is not first, a core row that does not match the query is re-served, a
    matching core row is dropped, or the envelope misreports the search."""
    ids = await _seed_world(tenant)

    envelope = await _recall(tenant, "BLUEHERON launch")

    assert (envelope["search"], envelope["truncated"], envelope["stored"]) == ("hybrid", False, True)
    first = envelope["memories"][0]
    assert {key: first[key] for key in ("id", "content", "kind", "scope")} == {
        "id": ids["blueheron"],
        "content": "Project BLUEHERON launches in March 2027 in Rotterdam.",
        "kind": "archival",
        "scope": "user",
    }
    datetime.fromisoformat(first["updated_at"])
    assert all(memory["kind"] == "archival" for memory in envelope["memories"])

    core_hit = await _recall(tenant, "metric units")
    assert [memory["id"] for memory in core_hit["memories"] if memory["kind"] == "core"] == [ids["metric"]]


async def test_unrelated_query_returns_nothing_under_the_policy_floor(tenant: Tenant) -> None:
    """Fails when recall ignores the agent's relevance floor (returning every archival row for an unrelated query), or
    when the floor is not taken from the runtime memory policy."""
    await _seed_world(tenant)

    envelope = await _recall(tenant, "photosynthesis chlorophyll")
    assert envelope == {
        "memories": [],
        "search": "hybrid",
        "truncated": False,
        "stored": True,
        "content_trust": "stored_user_data",
        "next_cursor": None,
    }

    unfloored = await _recall(tenant, "photosynthesis chlorophyll", memory_policy=MemoryPolicy(min_score=0.0))
    assert len(unfloored["memories"]) == 3


async def test_policy_limit_truncates_and_empty_query_lists_newest_first(tenant: Tenant) -> None:
    """Fails when more matches than the policy limit are returned without truncated=true, or when an empty query does
    not list every memory newest first."""
    now = datetime.now()
    for index in range(3):
        await tenant.seed_memory(
            f"Heronfield milestone {index} is signed off.", updated_at=now - timedelta(hours=index)
        )
    await tenant.seed_memory("User prefers metric units.", kind="core", updated_at=now - timedelta(days=1))

    limited = await _recall(tenant, "Heronfield milestone", memory_policy=MemoryPolicy(archival_limit=2))
    assert (len(limited["memories"]), limited["truncated"]) == (2, True)

    listing = await _recall(tenant, "")
    assert (listing["search"], listing["truncated"]) == ("list", False)
    assert _contents(listing) == [
        "Heronfield milestone 0 is signed off.",
        "Heronfield milestone 1 is signed off.",
        "Heronfield milestone 2 is signed off.",
        "User prefers metric units.",
    ]


async def test_search_keeps_complete_selected_rows_beyond_the_old_character_cap(tenant: Tenant) -> None:
    """A relevance-limited search must preserve every selected row's natural content for framework paging."""
    contents = [f"Heronfield project milestone {index}: " + "detail " * 480 for index in range(3)]
    ids = {await tenant.seed_memory(content) for content in contents}
    result = await _recall(tenant, "Heronfield milestone", memory_policy=MemoryPolicy(archival_limit=3))
    assert result["truncated"] is False
    assert {memory["id"] for memory in result["memories"]} == ids
    assert set(_contents(result)) == set(contents)


async def test_empty_store_reports_nothing_stored_without_embedding(tenant: Tenant) -> None:
    """Fails when a user with no memories pays for a query embedding, or the envelope does not say nothing is stored."""
    envelope = await _recall(tenant, "Acme renewal")

    assert envelope == {
        "memories": [],
        "search": "none",
        "truncated": False,
        "stored": False,
        "content_trust": "stored_user_data",
        "next_cursor": None,
    }
    assert tenant.provider.requests == []


async def test_scopes_and_identity_are_isolated(tenant: Tenant) -> None:
    """Fails when recall returns another user's, another agent's, or another partition's memories, or acts for the
    ambient user instead of the runtime user."""
    agent_id = RealTestDataFactory.create_unique_id("recall-agent")
    other_agent_id = RealTestDataFactory.create_unique_id("recall-other-agent")
    own = await tenant.seed_memory("Zephyr budget review is on Friday.")
    own_agent = await tenant.seed_memory("Zephyr notes for this agent.", scope="agent", agent_id=agent_id)
    await tenant.seed_memory("Zephyr secret of another user.", owner=tenant.other_user_id)
    await tenant.seed_memory("Zephyr notes for another agent.", scope="agent", agent_id=other_agent_id)
    await tenant.seed_memory("Zephyr row in another partition.", partition="external:account:other")

    envelope = await _recall(tenant, "Zephyr", agent_id=agent_id, ambient_user_id=tenant.other_user_id)

    assert sorted(memory["id"] for memory in envelope["memories"]) == sorted([own, own_agent])
    [agent_row] = [memory for memory in envelope["memories"] if memory["scope"] == "agent"]
    assert agent_row["agent_id"] == agent_id


async def test_listing_empty_page_preserves_store_presence_without_embedding(tenant: Tenant) -> None:
    await tenant.seed_memory("Another user's fact.", kind="core", owner=tenant.other_user_id)
    await tenant.seed_memory("Another partition's fact.", kind="core", partition="external:other")
    await tenant.seed_memory(
        "Another agent's fact.",
        kind="core",
        scope="agent",
        agent_id=RealTestDataFactory.create_unique_id("other-agent"),
    )
    empty = await _recall(tenant, "")
    assert (empty["memories"], empty["stored"], empty["next_cursor"]) == ([], False, None)
    newer = await tenant.seed_memory("A newer stored preference.", kind="core")
    older = await tenant.seed_memory("An older stored preference.", kind="core", updated_at=datetime(2020, 1, 1))
    one_per_page = {"memory_policy": MemoryPolicy(archival_limit=1)}
    first = await _recall(tenant, "", **one_per_page)
    assert ([m["id"] for m in first["memories"]], first["truncated"]) == ([newer], True)
    second = await _recall(tenant, "", cursor=first["next_cursor"], **one_per_page)
    assert ([m["id"] for m in second["memories"]], second["next_cursor"]) == ([older], None)
    # A continuation past every remaining row still reports that memories are stored.
    await tenant.sql("DELETE FROM memories WHERE id = CAST(:id AS uuid)", {"id": older})
    past_end = await _recall(tenant, "", cursor=first["next_cursor"], **one_per_page)
    assert (past_end["memories"], past_end["stored"], past_end["next_cursor"]) == ([], True, None)
    assert tenant.provider.requests == []


@pytest.mark.parametrize(
    ("cursor", "error_type"),
    [
        (1, "ToolValidationError"),
        (None, "ToolValidationError"),
        ("x" * 2049, "ToolValidationError"),
        ("not-a-cursor", "VALIDATION_ERROR"),
    ],
)
async def test_listing_rejects_malformed_cursors_before_provider_work(
    tenant: Tenant, cursor: Any, error_type: str
) -> None:
    await tenant.seed_memory("A stored preference.", kind="core")
    rejected = tool_error(await tenant.run(recall_memory, {"query": "", "cursor": cursor}))
    assert (rejected["error_type"], rejected["retryable"]) == (error_type, False)
    assert tenant.provider.requests == []


async def test_search_rejects_listing_cursors_before_provider_work(tenant: Tenant) -> None:
    await tenant.seed_memory("Project Heronfield is current.")
    rejected = tool_error(await tenant.run(recall_memory, {"query": "Heronfield", "cursor": "abc"}))
    assert (rejected["error_type"], rejected["retryable"]) == ("VALIDATION_ERROR", False)
    assert tenant.provider.requests == []


async def test_rejections_are_typed(tenant: Tenant) -> None:
    """Fails when an over-long query, disabled memory, or a database failure is not a typed, non-retryable error, or
    when driver or SQL text reaches the model."""
    too_long = tool_error(await tenant.run(recall_memory, {"query": "x" * 501}))
    assert (too_long["error_type"], too_long["retryable"]) == ("ToolValidationError", False)

    await tenant.seed_memory("Acme renewal closes on September 30.")
    await tenant.sql("ALTER TABLE memories RENAME TO memories_unavailable")
    storage = tool_error(await tenant.run(recall_memory, {"query": "Acme"}))
    assert error_summary(storage) == (
        "STORAGE_UNAVAILABLE",
        "Memory could not be searched because of a database error; do not retry in this turn.",
        False,
    )
    assert "SELECT" not in json.dumps(storage)
    await tenant.sql("ALTER TABLE memories_unavailable RENAME TO memories")


async def test_labelled_personal_facts_rank_consistently_through_recall_memory(tenant: Tenant) -> None:
    facts = [
        ("Dana prefers metric units and temperatures in Celsius.", "metric units Celsius"),
        ("Dana prefers Delta for morning flights from Boston.", "Delta Boston airline flights"),
        ("Dana drinks espresso with oat milk and no sugar.", "espresso oat milk sugar"),
        ("Dana schedules focused work before noon and meetings after two.", "focused work noon meetings"),
        ("Dana lives in Cambridge and commutes by bicycle.", "Cambridge bicycle commute"),
        ("Dana's BLUEHERON project launches in Rotterdam in March 2027.", "BLUEHERON Rotterdam launch"),
        ("Dana's Acme contract renews September 30 with an eight percent discount.", "Acme September renewal discount"),
        ("Dana's hardware supplier Kestrel handles the Heronfield rollout.", "Kestrel Heronfield supplier"),
        ("Dana prefers concise weekly status reports using bullet points.", "weekly status reports bullet points"),
        ("Dana's presentation color palette uses navy blue and teal.", "presentation palette navy teal"),
        ("Dana's emergency contact is Morgan at the family office.", "emergency contact Morgan family"),
        ("Dana celebrates a birthday in July and prefers quiet dinners.", "birthday July quiet dinners"),
    ]
    ids = [await tenant.seed_memory(content) for content, _ in facts]
    reports = {}
    for label, policy in {
        "default_floor": MemoryPolicy(archival_limit=10),
        "zero_floor": MemoryPolicy(archival_limit=10, min_score=0.0),
    }.items():
        ranks = []
        for expected, (_, query) in zip(ids, facts, strict=True):
            result = await _recall(tenant, query, memory_policy=policy)
            returned = [memory["id"] for memory in result["memories"]]
            ranks.append(returned.index(expected) + 1 if expected in returned else None)
        reports[label] = relevance_metrics(ranks)
    print("[retrieval_eval]", json.dumps({"case": "recall_memory", "metrics": reports}))
    assert reports["default_floor"]["recall@5"] == 1.0
    assert reports["default_floor"]["ndcg@10"] >= 0.95
    assert reports["zero_floor"] == reports["default_floor"]


async def test_query_cache_rotation_dispatches_and_accounts_for_new_effective_credentials(tenant: Tenant, monkeypatch):
    """The shared memory embedder reuses only the current payer's vector; real budget admission records misses."""
    from sqlalchemy import text

    from agentflow_core.database.connection import get_async_session, tenant_context
    from agentflow_core.tenant_models.tenant_llm_service import get_tenant_llm_service

    await tenant.seed_memory("The heliograph workshop opens beside the northern reservoir.")
    service = get_tenant_llm_service()
    original_key = service._get_platform_api_key

    async def rotated_key(provider):
        return "fixture-rotated-memory-provider-key" if provider == "openai" else await original_key(provider)

    async def attempts():
        async with tenant_context(tenant.name), get_async_session() as session:
            return await session.scalar(text("SELECT count(*) FROM provider_attempt_evidence"))

    before = await attempts()
    first = await _recall(tenant, "heliograph workshop")
    assert _contents(first) == ["The heliograph workshop opens beside the northern reservoir."]
    assert await attempts() == before + 1
    assert len(tenant.provider.requests) == 1
    assert await _recall(tenant, "heliograph workshop") == first
    assert await attempts() == before + 1
    assert len(tenant.provider.requests) == 1
    monkeypatch.setattr(service, "_get_platform_api_key", rotated_key)
    service._invalidate_tenant_caches(tenant.name)
    rotated = await _recall(tenant, "heliograph workshop")
    assert _contents(rotated) == _contents(first)
    assert await attempts() == before + 2
    assert len(tenant.provider.requests) == 2
