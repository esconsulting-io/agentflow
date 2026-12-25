"""Real PostgreSQL completion, claim fencing and interrupted maintenance coverage."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import timedelta
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
import sqlalchemy as sa

from agentflow_core import maintenance_progress as progress
from agentflow_core.database.connection import get_database
from agentflow_core.database.conversation_part_read_store import ConversationPartReadStore
from agentflow_core.memory import sleep_time
from agentflow_core.memory.store import MemoryStore
from agentflow_core.utils.datetime_utils import utc_now_aware
from tests.fixtures.principals import canonical_test_user_id
from tests.fixtures.tenant_model_policy import platform_model_policy, use_tenant_model_policy

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.usefixtures("processing_tenant")]


@pytest.fixture(autouse=True)
def isolate_pricing_circuit_breaker():
    blocked = set(sleep_time._local.pricing_blocked_tenants)
    sleep_time._local.pricing_blocked_tenants.clear()
    try:
        yield
    finally:
        sleep_time._local.pricing_blocked_tenants.clear()
        sleep_time._local.pricing_blocked_tenants.update(blocked)


@pytest.fixture
async def maintenance_conversation():
    db = await get_database()
    identity = uuid4().hex
    user = canonical_test_user_id(f"maintenance-{identity}")
    async with db.async_session_factory() as session:
        await session.execute(
            sa.text("""
            INSERT INTO conversations (id, owner_user_id, title, next_conversation_part_seq, origin_type)
            VALUES (:id, :user, 'maintenance fixture', 2, 'user_chat')
        """),
            {"id": identity, "user": user},
        )
        await session.execute(
            sa.text("""
            INSERT INTO conversation_parts (id, conversation_id, part_type, seq, content)
            VALUES (:id || '-user', :id, 'user', 0, 'We decided to publish the report on Friday.'),
                   (:id || '-agent', :id, 'agent_text', 1, 'The report deadline is Friday.')
        """),
            {"id": identity},
        )
        await session.commit()
    try:
        yield db, identity, user
    finally:
        async with db.async_session_factory() as session:
            await session.execute(sa.text("DELETE FROM memories WHERE owner_user_id = :user"), {"user": user})
            await session.execute(sa.text("DELETE FROM conversations WHERE id = :id"), {"id": identity})
            await session.commit()


async def _rows(db, identity):
    async with db.async_session_factory() as session:
        result = await session.execute(
            sa.text("""
            SELECT operation, completed_seq, claim_token, claim_scope_partition_key, last_outcome,
                   runtime_scope_snapshot, runtime_scope_snapshot_recorded
            FROM conversation_maintenance_progress WHERE conversation_id = :id ORDER BY operation
        """),
            {"id": identity},
        )
        return [dict(row) for row in result.mappings()]


async def _prepare(db, claim, through_seq=None):
    parts = await ConversationPartReadStore(db).get_conversation_parts(
        claim.conversation_id,
        parent_call_id=None,
        limit=1000,
        min_seq=claim.after_seq if claim.after_seq >= 0 else None,
    )
    through_seq = claim.through_seq if through_seq is None else through_seq
    return await progress.prepare_maintenance(claim, reviewed_parts=[p for p in parts if p.seq <= through_seq])


@pytest.mark.parametrize(("operation", "outcome"), [("memory", "unchanged"), ("wiki", "wiki_unchanged")])
async def test_completion_requires_the_exact_durable_application(maintenance_conversation, operation, outcome):
    db, identity, user = maintenance_conversation
    claim = await progress.claim_maintenance(identity, user, operation)
    assert claim is not None
    claim = await _prepare(db, claim)
    assert not await progress.finish_maintenance(claim, completed_seq=claim.through_seq, outcome=outcome)
    row = next(row for row in await _rows(db, identity) if row["operation"] == operation)
    assert row["completed_seq"] == claim.after_seq
    assert row["claim_token"] == claim.token
    assert await progress.record_maintenance_application(claim, outcome=outcome)
    assert not await progress.finish_maintenance(claim, completed_seq=claim.through_seq, outcome="wrong_outcome")
    assert not await progress.finish_maintenance(claim, completed_seq=None, outcome="preparation_error")
    assert await progress.finish_maintenance(claim, completed_seq=claim.through_seq, outcome=outcome)
    row = next(row for row in await _rows(db, identity) if row["operation"] == operation)
    assert row["completed_seq"] == claim.through_seq
    assert row["claim_token"] is None


async def test_duplicate_claims_and_stale_completion_preserve_independent_cursors(maintenance_conversation):
    db, identity, user = maintenance_conversation
    claims = await asyncio.gather(*(progress.claim_maintenance(identity, user, "memory") for _ in range(8)))
    winners = [claim for claim in claims if claim is not None]
    assert len(winners) == 1
    memory = await _prepare(db, winners[0], through_seq=0)
    wiki = await progress.claim_maintenance(identity, user, "wiki")
    assert wiki is not None
    wiki = await _prepare(db, wiki)
    assert await progress.record_maintenance_application(wiki, outcome="wiki_unchanged")
    assert await progress.finish_maintenance(wiki, completed_seq=1, outcome="wiki_unchanged")
    # A restarted process has no local state to consult: SQL remains authoritative.
    assert await progress.claim_maintenance(identity, user, "wiki") is None
    assert await progress.claim_maintenance(identity, user, "memory") is None
    assert await progress.record_maintenance_application(memory, outcome="unchanged")
    assert not await progress.finish_maintenance(replace(memory, token=uuid4()), completed_seq=0, outcome="unchanged")
    assert await progress.finish_maintenance(memory, completed_seq=0, outcome="unchanged")
    next_claim = await progress.claim_maintenance(identity, user, "memory")
    assert next_claim is not None and next_claim.after_seq == 0
    assert not await progress.finish_maintenance(memory, completed_seq=0, outcome="updated")
    rows = await _rows(db, identity)
    assert [(row["operation"], row["completed_seq"]) for row in rows] == [("memory", 0), ("wiki", 1)]


async def test_new_content_remains_pending_and_structural_edits_fence_completion(maintenance_conversation):
    db, identity, user = maintenance_conversation
    claim = await progress.claim_maintenance(identity, user, "memory")
    assert claim is not None
    claim = await _prepare(db, claim)
    async with db.async_session_factory() as session:
        await session.execute(
            sa.text(
                "UPDATE conversations SET next_conversation_part_seq = 4, "
                "structural_version = structural_version + 1 WHERE id = :id"
            ),
            {"id": identity},
        )
        await session.commit()
    with pytest.raises(ValueError, match="claimed sequence interval"):
        await progress.finish_maintenance(claim, completed_seq=3, outcome="unchanged")
    assert await progress.record_maintenance_application(claim, outcome="unchanged")
    assert await progress.finish_maintenance(claim, completed_seq=1, outcome="unchanged")
    async with db.async_session_factory() as session:
        await session.execute(
            sa.text("""
            INSERT INTO conversation_parts (id, conversation_id, part_type, seq, content)
            VALUES (:id || '-new', :id, 'user', 2, 'new decision'),
                   (:id || '-new2', :id, 'user', 3, 'new detail')
        """),
            {"id": identity},
        )
        await session.commit()
    new_claim = await progress.claim_maintenance(identity, user, "memory")
    assert new_claim is not None and (new_claim.after_seq, new_claim.through_seq) == (1, 3)
    new_claim = await _prepare(db, new_claim)
    assert await progress.record_maintenance_application(new_claim, outcome="updated")
    async with db.async_session_factory() as session:
        await session.execute(
            sa.text(
                "UPDATE conversation_parts SET content = 'revised after review' WHERE conversation_id = :id AND seq = 2"
            ),
            {"id": identity},
        )
        await session.commit()
    assert not await progress.finish_maintenance(new_claim, completed_seq=3, outcome="updated")
    assert (await _rows(db, identity))[0]["completed_seq"] == 1


async def _make_pre_epoch(db, identity):
    """Move the conversation and its existing parts entirely before the maintenance epoch."""
    async with db.async_session_factory() as session:
        eligible_since = await session.scalar(sa.text("SELECT eligible_since FROM conversation_maintenance_epoch"))
        before = eligible_since - timedelta(days=1)
        await session.execute(
            sa.text("UPDATE conversations SET created_at = :before, updated_at = :before WHERE id = :id"),
            {"id": identity, "before": before},
        )
        await session.execute(
            sa.text("UPDATE conversation_parts SET started_at = :before WHERE conversation_id = :id"),
            {"id": identity, "before": before},
        )
        await session.commit()
    return eligible_since


async def test_wrong_owner_conversations_are_never_enrolled(maintenance_conversation):
    db, identity, _user = maintenance_conversation
    assert await progress.claim_maintenance(identity, canonical_test_user_id("other-owner"), "memory") is None
    assert await _rows(db, identity) == []


async def test_scoped_claim_retains_and_fences_the_exact_partition(maintenance_conversation, monkeypatch):
    db, identity, user = maintenance_conversation
    downtown = "scope:v1:sha256:" + "a" * 64
    airport = "scope:v1:sha256:" + "b" * 64
    async with db.async_session_factory() as session:
        await session.execute(
            sa.text("UPDATE conversations SET scope_partition_key = :partition WHERE id = :id"),
            {"id": identity, "partition": downtown},
        )
        await session.commit()

    # The production gate remains fail closed in this preparation PR.
    assert await progress.claim_maintenance(identity, user, "wiki") is None
    assert await _rows(db, identity) == []

    monkeypatch.setattr(progress.settings, "RUNTIME_SCOPE_PARTITIONING_ENABLED", True)
    claim = await progress.claim_maintenance(identity, user, "wiki")
    assert claim is not None
    assert claim.scope_partition_key == downtown
    assert (await _rows(db, identity))[0]["claim_scope_partition_key"] == downtown

    claim = await _prepare(db, claim)
    assert await progress.record_maintenance_application(claim, outcome="wiki_unchanged")
    async with db.async_session_factory() as session:
        await session.execute(
            sa.text("UPDATE conversations SET scope_partition_key = :partition WHERE id = :id"),
            {"id": identity, "partition": airport},
        )
        await session.commit()

    assert not await progress.finish_maintenance(claim, completed_seq=claim.through_seq, outcome="wiki_unchanged")


async def test_fresh_owner_activity_reenrolls_legacy_progress_and_refreshes_scope(
    maintenance_conversation, monkeypatch
):
    """Fresh same-partition activity can refresh scope without resetting progress or stealing a claim."""
    from agentflow_core.context.tool_context import current_auth_principal
    from agentflow_core.database.connection import get_current_tenant
    from agentflow_core.execution.runtime_partition import current_runtime_scope_partition
    from agentflow_core.execution.runtime_scope_snapshot import RuntimeScopeSnapshot
    from agentflow_core.identity.principal import AuthenticatedPrincipal
    from agentflow_core.identity.scope_partition import canonical_scope_partition
    from agentflow_core.utils.principal_ref import parse_canonical_principal_id

    db, identity, user = maintenance_conversation

    async def memory_progress_row():
        return next(row for row in await _rows(db, identity) if row["operation"] == "memory")

    monkeypatch.setattr(progress.settings, "RUNTIME_SCOPE_PARTITIONING_ENABLED", True)
    eligible_since = await _make_pre_epoch(db, identity)
    scope_path = [{"provider": "directory", "scopeType": "account", "scopeId": "account-a"}]
    partition = canonical_scope_partition(get_current_tenant(), scope_path)
    async with db.async_session_factory() as session:
        await session.execute(
            sa.text(
                "UPDATE conversations SET scope_partition_key = :partition, "
                "next_conversation_part_seq = 3 WHERE id = :id"
            ),
            {"id": identity, "partition": partition},
        )
        await session.execute(
            sa.text("UPDATE conversation_parts SET started_at = :before WHERE conversation_id = :id"),
            {"id": identity, "before": eligible_since - timedelta(days=1)},
        )
        await session.execute(
            sa.text("""
            INSERT INTO conversation_parts (id, conversation_id, part_type, seq, content, started_at)
            VALUES (:part, :id, 'user', 2, 'A new scoped owner turn.', :after)
        """),
            {"part": f"{identity}-new-owner-turn", "id": identity, "after": eligible_since + timedelta(seconds=1)},
        )
        await session.execute(
            sa.text("""
            INSERT INTO conversation_maintenance_progress
                (conversation_id, operation, completed_seq,
                 runtime_scope_snapshot, runtime_scope_snapshot_recorded)
            VALUES (:id, 'memory', 0, NULL, false)
        """),
            {"id": identity},
        )
        await session.commit()

    principal = AuthenticatedPrincipal(
        identity=parse_canonical_principal_id(user),
        tenant_name=get_current_tenant(),
        runtime_provider="directory",
        runtime_scope_path=tuple(scope_path),
        runtime_effective_config={"settings": {"model": {"selectedChatAgentId": "agent-a"}}},
        runtime_context={"provider": "directory", "scopePath": scope_path},
    )
    expected_snapshot = RuntimeScopeSnapshot.capture(principal)
    principal_token = current_auth_principal.set(principal)
    try:
        assert current_runtime_scope_partition() == partition
        # A recovery-style claim cannot infer the missing original scope.
        assert await progress.claim_maintenance(identity, user, "memory") is None
        before = await memory_progress_row()
        assert before["completed_seq"] == 0
        assert before["runtime_scope_snapshot"] is None
        assert before["runtime_scope_snapshot_recorded"] is False

        claim = await progress.claim_maintenance(identity, user, "memory", allow_fresh_owner_activity=True)

        assert claim is not None
        assert (claim.after_seq, claim.through_seq) == (1, 2)
        assert claim.scope_partition_key == partition
        after = await memory_progress_row()
        assert after["completed_seq"] == 1
        assert after["runtime_scope_snapshot_recorded"] is True
        assert RuntimeScopeSnapshot.from_payload(after["runtime_scope_snapshot"]) == expected_snapshot

        claim = await _prepare(db, claim)
        assert await progress.record_maintenance_application(claim, outcome="unchanged")
        assert await progress.finish_maintenance(claim, completed_seq=2, outcome="unchanged")
        async with db.async_session_factory() as session:
            await session.execute(
                sa.text(
                    "INSERT INTO conversation_parts (id, conversation_id, part_type, seq, content) "
                    "VALUES (:part, :id, 'user', 3, 'A fresh turn with updated runtime configuration.')"
                ),
                {"part": f"{identity}-fresh-config-turn", "id": identity},
            )
            await session.execute(
                sa.text("UPDATE conversations SET next_conversation_part_seq = 4 WHERE id = :id"),
                {"id": identity},
            )
            await session.commit()

        principal_b = principal.model_copy(
            update={
                "runtime_effective_config": {"settings": {"model": {"selectedChatAgentId": "agent-b"}}},
                "runtime_context": {"provider": "directory", "scopePath": scope_path, "requestTag": "B"},
            }
        )
        expected_snapshot_b = RuntimeScopeSnapshot.capture(principal_b)
        principal_b_token = current_auth_principal.set(principal_b)
        try:
            assert current_runtime_scope_partition() == partition
            refreshed_claim = await progress.claim_maintenance(
                identity, user, "memory", allow_fresh_owner_activity=True
            )
            assert refreshed_claim is not None
            assert (refreshed_claim.after_seq, refreshed_claim.through_seq) == (2, 3)
            assert refreshed_claim.scope_partition_key == partition
            refreshed = await memory_progress_row()
            assert refreshed["completed_seq"] == 2
            assert refreshed["claim_token"] == refreshed_claim.token
            assert RuntimeScopeSnapshot.from_payload(refreshed["runtime_scope_snapshot"]) == expected_snapshot_b

            principal_c = principal.model_copy(
                update={
                    "runtime_effective_config": {"settings": {"model": {"selectedChatAgentId": "agent-c"}}},
                    "runtime_context": {"provider": "directory", "scopePath": scope_path, "requestTag": "C"},
                }
            )
            principal_c_token = current_auth_principal.set(principal_c)
            try:
                assert current_runtime_scope_partition() == partition
                assert (
                    await progress.claim_maintenance(identity, user, "memory", allow_fresh_owner_activity=True) is None
                )
            finally:
                current_auth_principal.reset(principal_c_token)

            still_owned = await memory_progress_row()
            assert still_owned["completed_seq"] == 2
            assert still_owned["claim_token"] == refreshed_claim.token
            assert RuntimeScopeSnapshot.from_payload(still_owned["runtime_scope_snapshot"]) == expected_snapshot_b
            refreshed_claim = await _prepare(db, refreshed_claim)
            assert await progress.record_maintenance_application(refreshed_claim, outcome="unchanged")
            assert await progress.finish_maintenance(refreshed_claim, completed_seq=3, outcome="unchanged")
        finally:
            current_auth_principal.reset(principal_b_token)
    finally:
        current_auth_principal.reset(principal_token)


async def test_pre_epoch_history_enrolls_at_the_boundary_without_replaying_it(maintenance_conversation):
    """New activity restores maintenance for an old conversation; its back-transcript stays unreviewed."""
    db, identity, user = maintenance_conversation
    await _make_pre_epoch(db, identity)

    # Nothing new yet: enrollment records the whole pre-epoch transcript as done
    # and there is no claimable work, so no paid review is possible.
    assert await progress.claim_maintenance(identity, user, "memory") is None
    assert [(row["operation"], row["completed_seq"]) for row in await _rows(db, identity)] == [("memory", 1)]

    async with db.async_session_factory() as session:
        await session.execute(
            sa.text("""
            INSERT INTO conversation_parts (id, conversation_id, part_type, seq, content)
            VALUES (:id || '-after', :id, 'user', 2, 'a question asked after the migration')
        """),
            {"id": identity},
        )
        await session.execute(
            sa.text("UPDATE conversations SET next_conversation_part_seq = 3 WHERE id = :id"), {"id": identity}
        )
        await session.commit()

    claim = await progress.claim_maintenance(identity, user, "memory")
    assert claim is not None and (claim.after_seq, claim.through_seq) == (1, 2)
    wiki = await progress.claim_maintenance(identity, user, "wiki")
    assert wiki is not None and (wiki.after_seq, wiki.through_seq) == (1, 2)


async def test_post_epoch_content_below_a_pre_epoch_sequence_is_never_declared_processed(maintenance_conversation):
    """Sequence order and start order can disagree, and the boundary must follow start order.

    Part sequences are block-reserved, so a row written after the epoch can carry
    a lower sequence than one written before it. Only the prefix strictly below
    the first post-epoch row is history; a highest-pre-epoch-sequence rule would
    silently mark the post-epoch row at seq 0 as already processed.
    """
    db, identity, user = maintenance_conversation
    eligible_since = await _make_pre_epoch(db, identity)
    async with db.async_session_factory() as session:
        await session.execute(
            sa.text("UPDATE conversation_parts SET started_at = :after WHERE conversation_id = :id AND seq = 0"),
            {"id": identity, "after": eligible_since + timedelta(seconds=1)},
        )
        await session.commit()

    claim = await progress.claim_maintenance(identity, user, "memory")
    assert claim is not None and (claim.after_seq, claim.through_seq) == (-1, 1)


async def test_pending_scan_selects_unclaimed_behind_conversations_and_leaves_claims_alone(maintenance_conversation):
    """The scan spends its slots on real work: no un-enrolled, complete, claimed or unsettled rows."""
    db, identity, user = maintenance_conversation
    others = {}
    async with db.async_session_factory() as session:
        for name in ("unenrolled", "complete", "claimed", "unsettled"):
            others[name] = f"{identity}-{name}"
            await session.execute(
                sa.text("""
                INSERT INTO conversations (id, owner_user_id, title, next_conversation_part_seq, updated_at,
                origin_type)
                VALUES (:id, :user, 'scan fixture', 2, now() - interval '1 hour', 'user_chat')
            """),
                {"id": others[name], "user": user},
            )
        await session.execute(
            sa.text("UPDATE conversations SET updated_at = now() WHERE id = :id"), {"id": others["unsettled"]}
        )
        await session.execute(
            sa.text("""
            INSERT INTO conversation_maintenance_progress
                (conversation_id, operation, completed_seq,
                 runtime_scope_snapshot, runtime_scope_snapshot_recorded)
            VALUES (:complete, 'memory', 1, NULL, true),
                   (:claimed, 'memory', -1, NULL, true),
                   (:unsettled, 'memory', -1, NULL, true)
        """),
            {"complete": others["complete"], "claimed": others["claimed"], "unsettled": others["unsettled"]},
        )
        await session.execute(
            sa.text("""
            UPDATE conversation_maintenance_progress SET claim_token = gen_random_uuid(), claimed_through_seq = 1
            WHERE conversation_id = :id
        """),
            {"id": others["claimed"]},
        )
        await session.execute(
            sa.text("UPDATE conversations SET updated_at = now() - interval '1 hour' WHERE id = :id"), {"id": identity}
        )
        await session.commit()
    # ``conversation`` itself enrolls on this claim and is released with work still pending.
    claim = await progress.claim_maintenance(identity, user, "memory")
    assert claim is not None
    # A benign release stays immediately eligible; reconciliation intentionally backs
    # off unknown outcomes such as ``released``.
    assert await progress.finish_maintenance(claim, completed_seq=None, outcome="paused")

    statements = []

    def count(_connection, _cursor, statement, _parameters, _context, _executemany):
        statements.append(statement)

    sa.event.listen(db.engine.sync_engine, "before_cursor_execute", count)
    try:
        pending = await progress.select_pending_maintenance(settle_delay_seconds=30, limit=100)
        sa.event.remove(db.engine.sync_engine, "before_cursor_execute", count)
        assert len(statements) == 1
        assert [item.conversation_id for item in pending] == [identity]
        assert pending[0].user_id == user
    finally:
        async with db.async_session_factory() as session:
            await session.execute(
                sa.text("DELETE FROM conversations WHERE id = ANY(:ids)"), {"ids": list(others.values())}
            )
            await session.commit()


async def test_the_scan_the_wakeup_check_and_the_claim_agree_on_what_is_pending(maintenance_conversation):
    """Fails if the three sites that decide "has unclaimed work" ever disagree.

    ``select_pending_maintenance``, ``has_claimable_maintenance`` and
    ``claim_maintenance`` compose one shared predicate, so a divergence cannot be
    written by accident; this proves the composition is correct at each site over
    the same rows -- behind, complete, claimed, inactive, partitioned -- and that
    claiming the pending row withdraws it from both readers at once.
    """
    db, _identity, user = maintenance_conversation
    names = (
        "behind",
        "complete",
        "claimed",
        "inactive",
        "partitioned",
        "suspended",
        "backed_off",
        "parented",
        "replaced",
        "pending_reflection",
    )
    fixtures = {name: f"{uuid4().hex}" for name in names}
    async with db.async_session_factory() as session:
        for name, other in fixtures.items():
            await session.execute(
                sa.text("""
                INSERT INTO conversations (id, owner_user_id, title, next_conversation_part_seq, updated_at,
                                           archived_at, scope_partition_key, origin_type)
                VALUES (:id, :user, 'predicate fixture', 2, now() - interval '1 hour',
                    CASE WHEN :active THEN NULL ELSE now() END, :partition, 'user_chat')
            """),
                {
                    "id": other,
                    "user": user,
                    "active": name != "inactive",
                    "partition": "partitioned-scope" if name == "partitioned" else None,
                },
            )
            await session.execute(
                sa.text("""
                INSERT INTO conversation_maintenance_progress
                    (conversation_id, operation, completed_seq,
                     failure_streak, retry_not_before, runtime_scope_snapshot, runtime_scope_snapshot_recorded)
                VALUES (:id, 'memory', :completed, :failure_streak, :retry_not_before, 'null'::jsonb, true)
            """),
                {
                    "id": other,
                    "completed": 1 if name == "complete" else -1,
                    "failure_streak": progress.MAX_NO_PROGRESS_STREAK if name == "suspended" else 0,
                    "retry_not_before": None,
                },
            )
            await session.execute(
                sa.text("""
                INSERT INTO conversation_parts (id, conversation_id, part_type, seq, content)
                VALUES (:id || '-user', :id, 'user', 0, 'Pending fixture content'),
                       (:id || '-agent', :id, 'agent_text', 1, 'Pending fixture response')
            """),
                {"id": other},
            )
            if name == "parented":
                await session.execute(
                    sa.text("UPDATE conversation_parts SET parent_call_id = 'child-call' WHERE conversation_id = :id"),
                    {"id": other},
                )
            elif name == "replaced":
                await session.execute(
                    sa.text("UPDATE conversation_parts SET replaced_at = now() WHERE conversation_id = :id"),
                    {"id": other},
                )
            elif name == "pending_reflection":
                await session.execute(
                    sa.text("UPDATE conversation_parts SET status = 'pending_reflection' WHERE conversation_id = :id"),
                    {"id": other},
                )
        await session.execute(
            sa.text("""
            UPDATE conversation_maintenance_progress SET claim_token = gen_random_uuid(), claimed_through_seq = 1
            WHERE conversation_id = :id
        """),
            {"id": fixtures["claimed"]},
        )
        await session.execute(
            sa.text("""
            UPDATE conversation_maintenance_progress
            SET retry_not_before = now() + interval '1 hour'
            WHERE conversation_id = :id AND operation = 'memory'
        """),
            {"id": fixtures["backed_off"]},
        )
        await session.commit()
    try:
        scanned = {
            item.conversation_id
            for item in await progress.select_pending_maintenance(settle_delay_seconds=30, limit=100)
        }
        wakeup = {name: await progress.has_claimable_maintenance(other, user) for name, other in fixtures.items()}
        claimable = {name for name, other in fixtures.items() if other in scanned}

        assert wakeup == {n: n == "behind" for n in names}
        assert claimable == {name for name, pending in wakeup.items() if pending}

        claims = {name: await progress.claim_maintenance(other, user, "memory") for name, other in fixtures.items()}
        assert {name for name, claim in claims.items() if claim is not None} == claimable

        assert not await progress.has_claimable_maintenance(fixtures["behind"], user)
        assert fixtures["behind"] not in {
            item.conversation_id
            for item in await progress.select_pending_maintenance(settle_delay_seconds=30, limit=100)
        }

        async with db.async_session_factory() as session:
            await session.execute(
                sa.text("""
                UPDATE conversation_maintenance_progress
                SET retry_not_before = now() - interval '1 second'
                WHERE conversation_id = :id AND operation = 'memory'
            """),
                {"id": fixtures["backed_off"]},
            )
            await session.commit()
        assert await progress.has_claimable_maintenance(fixtures["backed_off"], user)
        assert fixtures["backed_off"] in {
            item.conversation_id
            for item in await progress.select_pending_maintenance(settle_delay_seconds=30, limit=100)
        }
        assert await progress.claim_maintenance(fixtures["backed_off"], user, "memory") is not None
    finally:
        async with db.async_session_factory() as session:
            await session.execute(
                sa.text("DELETE FROM conversations WHERE id = ANY(:ids)"), {"ids": list(fixtures.values())}
            )
            await session.commit()


async def test_unused_sequence_reservation_does_not_make_completed_work_pending(maintenance_conversation):
    """A block-reserved cursor ahead of persisted parts is capacity, not source work."""
    db, identity, user = maintenance_conversation
    claim = await progress.claim_maintenance(identity, user, "memory")
    assert claim is not None
    claim = await _prepare(db, claim)
    assert await progress.record_maintenance_application(claim, outcome="unchanged")
    assert await progress.finish_maintenance(claim, completed_seq=1, outcome="unchanged")

    async with db.async_session_factory() as session:
        await session.execute(
            sa.text("""
            UPDATE conversations
            SET next_conversation_part_seq = 65538, updated_at = now() - interval '1 hour'
            WHERE id = :id
        """),
            {"id": identity},
        )
        await session.commit()

    assert not await progress.has_claimable_maintenance(identity, user)
    assert await progress.claim_maintenance(identity, user, "memory") is None
    assert identity not in {
        item.conversation_id for item in await progress.select_pending_maintenance(settle_delay_seconds=30, limit=100)
    }


async def test_pending_scan_rotates_an_attempted_conversation_behind_the_rest_of_the_backlog(maintenance_conversation):
    """Fairness: the oldest pending row cannot monopolise every tick, because attempting it stamps it."""
    db, identity, user = maintenance_conversation
    backlog = [f"{identity}-backlog-{index}" for index in range(2)]
    async with db.async_session_factory() as session:
        await session.execute(
            sa.text("UPDATE conversations SET updated_at = now() - interval '1 hour' WHERE id = :id"), {"id": identity}
        )
        for other in backlog:
            await session.execute(
                sa.text("""
                INSERT INTO conversations (id, owner_user_id, title, next_conversation_part_seq, updated_at,
                origin_type)
                VALUES (:id, :user, 'backlog fixture', 2, now() - interval '1 hour', 'user_chat')
            """),
                {"id": other, "user": user},
            )
            await session.execute(
                sa.text("""
                INSERT INTO conversation_maintenance_progress
                    (conversation_id, operation, completed_seq, updated_at,
                     runtime_scope_snapshot, runtime_scope_snapshot_recorded)
                VALUES (:id, 'memory', -1, now() - interval '1 day', 'null'::jsonb, true)
            """),
                {"id": other},
            )
            await session.execute(
                sa.text("""
                INSERT INTO conversation_parts (id, conversation_id, part_type, seq, content)
                VALUES (:id || '-user', :id, 'user', 0, 'Backlog fixture content'),
                       (:id || '-agent', :id, 'agent_text', 1, 'Backlog fixture response')
            """),
                {"id": other},
            )
        await session.commit()
    try:
        first = await progress.select_pending_maintenance(settle_delay_seconds=30, limit=1)
        assert [item.conversation_id for item in first] == [backlog[0]]
        claim = await progress.claim_maintenance(backlog[0], user, "memory")
        assert claim is not None
        assert await progress.finish_maintenance(claim, completed_seq=None, outcome="paused")

        second = await progress.select_pending_maintenance(settle_delay_seconds=30, limit=1)
        assert [item.conversation_id for item in second] == [backlog[1]]
    finally:
        async with db.async_session_factory() as session:
            await session.execute(sa.text("DELETE FROM conversations WHERE id = ANY(:ids)"), {"ids": backlog})
            await session.commit()


@pytest.mark.parametrize("part_count", [2, 1000])
async def test_claim_and_completion_sql_count_is_independent_of_transcript_size(maintenance_conversation, part_count):
    db, identity, user = maintenance_conversation
    async with db.async_session_factory() as session:
        await session.execute(
            sa.text("UPDATE conversations SET next_conversation_part_seq = :size WHERE id = :id"),
            {"id": identity, "size": part_count},
        )
        await session.commit()
    async with db.async_session_factory() as session:
        await session.execute(
            sa.text("""
            INSERT INTO conversation_parts (id, conversation_id, part_type, seq, content)
            SELECT :id || '-part-' || n, :id, 'user', n, 'Additional reviewed content'
            FROM generate_series(2, :size - 1) n
        """),
            {"id": identity, "size": part_count},
        )
        await session.commit()
    statements = []

    def count(_connection, _cursor, statement, _parameters, _context, _executemany):
        statements.append(statement)

    sa.event.listen(db.engine.sync_engine, "before_cursor_execute", count)
    try:
        claim = await progress.claim_maintenance(identity, user, "memory")
        assert claim is not None
        claim = await _prepare(db, claim)
        assert await progress.record_maintenance_application(claim, outcome="unchanged")
        assert await progress.finish_maintenance(claim, completed_seq=part_count - 1, outcome="unchanged")
    finally:
        sa.event.remove(db.engine.sync_engine, "before_cursor_execute", count)
    assert len(statements) == 8


def _no_archival_candidates(monkeypatch):
    """No archived memory resembles the slice, so the review weighs core memories only and embeds nothing."""
    monkeypatch.setattr(sleep_time, "resolve_memory_embedding_model", AsyncMock(return_value="test-embedding-model"))
    monkeypatch.setattr(sleep_time, "embed_memory_query", AsyncMock(return_value=[0.0]))
    monkeypatch.setattr(sleep_time, "select_archival_candidates", AsyncMock(return_value=[]))


def _runtime(monkeypatch, captured):
    # The memory review and wiki curator resolve a strict-JSON chat model through the real model waterfall.
    use_tenant_model_policy(monkeypatch, platform_model_policy(enabled={"openai/gpt-5.4-mini"}))
    monkeypatch.setattr(sleep_time, "CREATION_DELAY_SECONDS", 0)
    monkeypatch.setattr(sleep_time, "get_shared_redis", AsyncMock(return_value=None))
    monkeypatch.setattr(sleep_time, "validate_memory_embedding_pricing", AsyncMock())
    monkeypatch.setattr(sleep_time, "fire_and_forget", lambda coro, **_kwargs: captured.append(coro))
    monkeypatch.setattr(sleep_time.settings, "AGENTFLOW_SLEEP_TIME_ENABLED", True)

    async def wiki(**kwargs):
        kwargs["outcome"]("wiki_unchanged")

    wiki_call = AsyncMock(side_effect=wiki)
    monkeypatch.setattr(sleep_time, "run_sleep_time_wiki_curation", wiki_call)
    return wiki_call


async def test_worker_model_input_is_bound_to_the_claimed_conversation_owner(
    maintenance_conversation, processing_tenant, monkeypatch
):
    """A same-tenant conversation is still a foreign confidentiality domain.

    Exercise the production scheduler through claim, part load and the final
    provider request.  The negative marker proves this is not an empty-result
    test and catches broad part loads before they can become model input.
    """
    import json

    db, identity, user = maintenance_conversation
    foreign_identity = uuid4().hex
    foreign_user = canonical_test_user_id(f"maintenance-foreign-{foreign_identity}")
    owner_marker = f"OWNER_PROMPT_{uuid4().hex}"
    foreign_marker = f"FOREIGN_PROMPT_{uuid4().hex}"
    captured = []
    _runtime(monkeypatch, captured)
    _no_archival_candidates(monkeypatch)

    async with db.async_session_factory() as session:
        await session.execute(
            sa.text("UPDATE conversation_parts SET content = :marker WHERE conversation_id = :id"),
            {"id": identity, "marker": owner_marker},
        )
        await session.execute(
            sa.text("""
            INSERT INTO conversations (id, owner_user_id, title, next_conversation_part_seq, origin_type)
            VALUES (:id, :user, 'foreign maintenance fixture', 2, 'user_chat')
            """),
            {"id": foreign_identity, "user": foreign_user},
        )
        await session.execute(
            sa.text("""
            INSERT INTO conversation_parts (id, conversation_id, part_type, seq, content)
            VALUES (:id || '-user', :id, 'user', 0, :marker),
                   (:id || '-agent', :id, 'agent_text', 1, :marker)
            """),
            {"id": foreign_identity, "marker": foreign_marker},
        )
        await session.commit()

    await MemoryStore(db).create_memory(foreign_user, "user", None, "core", foreign_marker)

    llm = SimpleNamespace(
        create_chat_completion=AsyncMock(
            return_value=SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps({"operations": []})))]
            )
        )
    )
    monkeypatch.setattr("agentflow_core.utils.service_registry.ServiceRegistry.get", lambda *_args: llm)

    try:
        sleep_time.schedule_memory_creation(identity, foreign_user, processing_tenant)
        await captured.pop()
        llm.create_chat_completion.assert_not_awaited()
        assert await _rows(db, identity) == []

        sleep_time._schedule_counter.clear()
        sleep_time.schedule_memory_creation(identity, user, processing_tenant)
        await captured.pop()

        messages = llm.create_chat_completion.await_args.kwargs["messages"]
        provider_input = json.dumps(messages)
        assert owner_marker in provider_input
        assert foreign_marker not in provider_input

    finally:
        async with db.async_session_factory() as session:
            await session.execute(sa.text("DELETE FROM memories WHERE owner_user_id = :user"), {"user": foreign_user})
            await session.execute(sa.text("DELETE FROM conversations WHERE id = :id"), {"id": foreign_identity})
            await session.commit()


async def test_wiki_curator_model_input_cannot_load_another_users_same_path(maintenance_conversation, monkeypatch):
    """Composite Wiki ownership must survive all the way into model input."""
    import json

    from agentflow_core.execution.runtime_partition import PersonalScopePartition
    from agentflow_core.wiki.sleep_time_curator import run_sleep_time_wiki_curation
    from agentflow_core.wiki.wiki_service import upsert_wiki_page

    _db, identity, user = maintenance_conversation
    foreign_user = canonical_test_user_id(f"wiki-foreign-{uuid4().hex}")
    path = f"projects/isolation-{uuid4().hex}.md"
    foreign_only_path = f"projects/discuss-{uuid4().hex}.md"
    owner_marker = f"OWNER_WIKI_PROMPT_{uuid4().hex}"
    foreign_marker = f"FOREIGN_WIKI_PROMPT_{uuid4().hex}"
    legacy = PersonalScopePartition(None)
    await upsert_wiki_page(user, path, owner_marker, partition=legacy)
    await upsert_wiki_page(foreign_user, path, foreign_marker, partition=legacy)
    await upsert_wiki_page(foreign_user, foreign_only_path, foreign_marker, partition=legacy)

    llm = SimpleNamespace(
        create_chat_completion=AsyncMock(
            side_effect=[
                SimpleNamespace(
                    choices=[
                        SimpleNamespace(
                            message=SimpleNamespace(
                                content=json.dumps({"action": "update", "path": path, "confidence": "high"})
                            )
                        )
                    ]
                ),
                SimpleNamespace(
                    choices=[
                        SimpleNamespace(
                            message=SimpleNamespace(content=json.dumps({"unchanged": True, "content": None}))
                        )
                    ]
                ),
            ]
        )
    )
    monkeypatch.setattr("agentflow_core.utils.service_registry.ServiceRegistry.get", lambda *_args: llm)
    monkeypatch.setattr("agentflow_core.wiki.sleep_time_curator.get_tenant_id", lambda: "isolation-test")
    monkeypatch.setattr(
        "agentflow_core.llm.tenant_resolution.resolve_task_model",
        AsyncMock(return_value=SimpleNamespace(model="openai/gpt-4.1-mini")),
    )

    try:
        await run_sleep_time_wiki_curation(
            conversation_id=identity,
            user_id=user,
            conversation_text=f"Discuss {path}",
            scope_partition_key=None,
            outcome=lambda *_args, **_kwargs: None,
        )

        provider_input = json.dumps([call.kwargs["messages"] for call in llm.create_chat_completion.await_args_list])
        assert owner_marker in provider_input
        assert foreign_marker not in provider_input
        assert foreign_only_path not in provider_input
    finally:
        db = await get_database()
        async with db.async_session_factory() as session:
            await session.execute(
                sa.text("DELETE FROM wiki_pages WHERE owner_user_id = ANY(:users)"),
                {"users": [user, foreign_user]},
            )
            await session.commit()


async def test_recovery_does_not_repay_wiki_when_memory_failed(
    maintenance_conversation, processing_tenant, monkeypatch
):
    db, identity, user = maintenance_conversation
    captured = []
    wiki = _runtime(monkeypatch, captured)

    async def uncertain_memory(**kwargs):
        kwargs["on_provider_dispatch"]()
        raise RuntimeError("memory write outcome uncertain")

    memory = AsyncMock(side_effect=uncertain_memory)
    monkeypatch.setattr(sleep_time, "review_memory", memory)
    for _ in range(4):
        sleep_time._schedule_counter.clear()
        sleep_time.schedule_memory_creation(identity, user, processing_tenant)
        await captured.pop()
    memory.assert_awaited_once()
    wiki.assert_awaited_once()
    rows = await _rows(db, identity)
    assert rows[0]["completed_seq"] == -1 and rows[0]["claim_token"] is not None
    assert rows[1]["completed_seq"] == 1 and rows[1]["claim_token"] is None


@pytest.mark.parametrize("crash_point", ["provider_response", "after_apply", "after_checkpoint"])
async def test_crash_boundaries_do_not_automatically_repeat_paid_work(
    maintenance_conversation, processing_tenant, monkeypatch, crash_point
):
    import json

    db, identity, user = maintenance_conversation
    captured = []
    _runtime(monkeypatch, captured)
    _no_archival_candidates(monkeypatch)
    payload = {
        "operations": [
            {
                "action": "add",
                "memory_number": None,
                "scope": "user",
                "agent_id": None,
                "kind": "core",
                "content": "Report deadline is Friday",
                "valid_until": None,
                "set_valid_until": False,
            }
        ]
    }

    async def provider(**_kwargs):
        if crash_point == "provider_response":
            _kwargs["_on_provider_dispatch"]()
            raise asyncio.CancelledError()
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(payload)))])

    llm = SimpleNamespace(create_chat_completion=AsyncMock(side_effect=provider))
    monkeypatch.setattr("agentflow_core.utils.service_registry.ServiceRegistry.get", lambda *_args: llm)
    apply = sleep_time.apply_memory_operations

    async def apply_then_crash(*args, **kwargs):
        result = await apply(*args, **kwargs)
        if crash_point == "after_apply":
            raise asyncio.CancelledError()
        return result

    monkeypatch.setattr(sleep_time, "apply_memory_operations", apply_then_crash)
    finish = sleep_time.finish_maintenance

    async def finish_then_crash(*args, **kwargs):
        if args[0].operation == "memory":
            assert llm.create_chat_completion.call_args.kwargs["context"].call_id == str(args[0].token)
        result = await finish(*args, **kwargs)
        if crash_point == "after_checkpoint":
            raise asyncio.CancelledError()
        return result

    monkeypatch.setattr(sleep_time, "finish_maintenance", finish_then_crash)
    sleep_time.schedule_memory_creation(identity, user, processing_tenant)
    with pytest.raises(asyncio.CancelledError):
        await captured.pop()
    monkeypatch.setattr(sleep_time, "finish_maintenance", finish)
    for _ in range(3):
        sleep_time._schedule_counter.clear()
        sleep_time.schedule_memory_creation(identity, user, processing_tenant)
        await captured.pop()
    llm.create_chat_completion.assert_awaited_once()
    if crash_point == "after_apply":
        report = await progress.reconcile_maintenance_claims(processing_tenant)
        assert report.completed_applied == 1
    usage_context = llm.create_chat_completion.call_args.kwargs["context"]
    assert usage_context.conversation_id == identity
    assert usage_context.call_id is not None
    async with db.async_session_factory() as session:
        count = await session.scalar(
            sa.text("SELECT count(*) FROM memories WHERE owner_user_id = :user"), {"user": user}
        )
    assert count == (0 if crash_point == "provider_response" else 1)
    memory_row = (await _rows(db, identity))[0]
    assert memory_row["completed_seq"] == (1 if crash_point in {"after_apply", "after_checkpoint"} else -1)


async def test_claim_tokens_cannot_cross_tenant_databases(maintenance_conversation):
    from agentflow_core.database.connection import _tenant_database_registry, tenant_context
    from agentflow_core.database.tenant_provisioning import TenantProvisioner
    from tests.fixtures.session_database import clone_migrated_tenant

    db, identity, user = maintenance_conversation
    original = await progress.claim_maintenance(identity, user, "memory")
    assert original is not None
    other = f"maintenance-isolation-{uuid4().hex[:12]}"
    provisioner = TenantProvisioner()
    await clone_migrated_tenant(other)
    try:
        async with tenant_context(other):
            other_db = await get_database()
            async with other_db.async_session_factory() as session:
                await session.execute(
                    sa.text("""
                    INSERT INTO conversations (id, owner_user_id, next_conversation_part_seq, origin_type)
                    VALUES (:id, :user, 2, 'user_chat')
                """),
                    {"id": identity, "user": user},
                )
                await session.execute(
                    sa.text("""
                    INSERT INTO conversation_parts (id, conversation_id, part_type, seq, content)
                    VALUES (:id || '-user', :id, 'user', 0, 'Tenant-isolated content'),
                           (:id || '-agent', :id, 'agent_text', 1, 'Tenant-isolated response')
                """),
                    {"id": identity},
                )
                await session.commit()
            other_claim = await progress.claim_maintenance(identity, user, "memory")
            assert other_claim is not None and other_claim.token != original.token
            assert not await progress.finish_maintenance(original, completed_seq=None, outcome="foreign")
            assert (await _rows(other_db, identity))[0]["claim_token"] == other_claim.token
        assert (await _rows(db, identity))[0]["claim_token"] == original.token
    finally:
        entry = _tenant_database_registry.detach_for_testing(other)
        if entry is not None:
            await entry.close()
        result = await provisioner.deprovision_tenant(other, force=True, deprovision_s3_bucket=False)
        assert result.database_dropped


async def test_migrated_maintenance_tables_match_the_canonical_schema(maintenance_conversation):
    from alembic.autogenerate import compare_metadata
    from alembic.migration import MigrationContext

    from agentflow_core.database.migration_models import Base

    db, _identity, _user = maintenance_conversation
    names = {"conversation_maintenance_epoch", "conversation_maintenance_progress"}
    metadata = Base.metadata

    def compare(connection):
        context = MigrationContext.configure(
            connection,
            opts={
                "include_name": lambda name, kind, _parent: name in names if kind == "table" else True,
                "include_object": lambda obj, _name, kind, _reflected, _compare: (
                    obj.name in names if kind == "table" else obj.table.name in names
                ),
                "compare_type": True,
            },
        )
        return compare_metadata(context, metadata)

    async with db.engine.connect() as connection:
        assert await connection.run_sync(compare) == []


async def test_cancellation_before_provider_dispatch_releases_claim(
    maintenance_conversation, processing_tenant, monkeypatch
):
    db, identity, user = maintenance_conversation
    captured = []
    _runtime(monkeypatch, captured)
    preflight_started = asyncio.Event()

    async def wait_in_preflight(_tenant_id):
        preflight_started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(sleep_time, "validate_memory_embedding_pricing", wait_in_preflight)
    sleep_time.schedule_memory_creation(identity, user, processing_tenant)
    task = asyncio.create_task(captured.pop())
    await preflight_started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    rows = await _rows(db, identity)
    assert rows and all(row["claim_token"] is None for row in rows)


@pytest.mark.parametrize("interruption", ["cancel", "error"])
async def test_claim_acquisition_interruption_after_commit_releases_claim(
    maintenance_conversation, monkeypatch, interruption
):
    db, identity, user = maintenance_conversation
    real_scope = progress.tenant_session_scope
    committed = asyncio.Event()
    release_commit = asyncio.Event()
    session_count = 0

    @asynccontextmanager
    async def interrupted_sessions(session_arg):
        nonlocal session_count
        session_count += 1
        async with real_scope(session_arg) as session:
            if session_count == 1:
                real_commit = session.commit

                async def interrupted_commit():
                    await real_commit()
                    committed.set()
                    if interruption == "cancel":
                        await release_commit.wait()
                    else:
                        raise RuntimeError("after commit")

                session.commit = interrupted_commit
            yield session

    monkeypatch.setattr(progress, "tenant_session_scope", interrupted_sessions)
    task = asyncio.create_task(progress.claim_maintenance(identity, user, "memory"))
    await committed.wait()
    if interruption == "cancel":
        task.cancel()
        release_commit.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        with pytest.raises(RuntimeError, match="after commit"):
            await task
    assert (await _rows(db, identity))[0]["claim_token"] is None


async def test_second_cancellation_cannot_interrupt_pre_dispatch_abandonment(
    maintenance_conversation, processing_tenant, monkeypatch
):
    db, identity, user = maintenance_conversation
    captured = []
    _runtime(monkeypatch, captured)
    preflight_started = asyncio.Event()
    cleanup_started = asyncio.Event()
    release_cleanup = asyncio.Event()
    real_abandon = progress.abandon_maintenance

    async def wait_in_preflight(_tenant_id):
        preflight_started.set()
        await asyncio.Event().wait()

    async def blocked_abandon(claim, *, outcome):
        cleanup_started.set()
        await release_cleanup.wait()
        return await real_abandon(claim, outcome=outcome)

    monkeypatch.setattr(sleep_time, "abandon_maintenance_safely", progress.abandon_maintenance_safely)
    monkeypatch.setattr(progress, "abandon_maintenance", blocked_abandon)
    monkeypatch.setattr(sleep_time, "validate_memory_embedding_pricing", wait_in_preflight)
    sleep_time.schedule_memory_creation(identity, user, processing_tenant)
    task = asyncio.create_task(captured.pop())
    await preflight_started.wait()
    task.cancel()
    await cleanup_started.wait()
    task.cancel()
    release_cleanup.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert all(row["claim_token"] is None for row in await _rows(db, identity))


async def test_failure_after_prepare_but_before_provider_dispatch_releases_claim(
    maintenance_conversation, processing_tenant, monkeypatch
):
    db, identity, user = maintenance_conversation
    captured = []
    _runtime(monkeypatch, captured)
    monkeypatch.setattr(
        sleep_time.SettingsReader, "get_settings", AsyncMock(side_effect=RuntimeError("settings unavailable"))
    )

    sleep_time.schedule_memory_creation(identity, user, processing_tenant)
    await captured.pop()

    rows = await _rows(db, identity)
    assert rows[0]["operation"] == "memory" and rows[0]["claim_token"] is None
    assert rows[1]["operation"] == "wiki" and rows[1]["completed_seq"] == 1
    for continuation in captured:
        continuation.close()


async def test_post_provider_disabled_outcome_retains_claim(maintenance_conversation, processing_tenant, monkeypatch):
    db, identity, user = maintenance_conversation
    captured = []
    _runtime(monkeypatch, captured)

    async def disabled_after_dispatch(**kwargs):
        kwargs["on_provider_dispatch"]()
        kwargs["outcome"]("skipped_disabled")

    monkeypatch.setattr(sleep_time, "review_memory", disabled_after_dispatch)
    sleep_time.schedule_memory_creation(identity, user, processing_tenant)
    await captured.pop()
    memory = (await _rows(db, identity))[0]
    assert memory["operation"] == "memory"
    assert memory["claim_token"] is not None
    assert memory["completed_seq"] == -1


async def test_claimable_check_failure_preserves_one_conservative_wakeup(
    maintenance_conversation, processing_tenant, monkeypatch
):
    _db, identity, user = maintenance_conversation
    captured = []
    _runtime(monkeypatch, captured)

    async def unchanged(**kwargs):
        kwargs["outcome"]("unchanged")

    monkeypatch.setattr(sleep_time, "review_memory", unchanged)
    monkeypatch.setattr(sleep_time, "has_claimable_maintenance", AsyncMock(side_effect=RuntimeError("db unavailable")))
    sleep_time.schedule_memory_creation(identity, user, processing_tenant)
    await captured.pop()
    assert len(captured) == 1
    captured.pop().close()


async def test_wiki_missing_pricing_reaches_outer_circuit_and_releases_no_dispatch_claim(
    maintenance_conversation, processing_tenant, monkeypatch
):
    from agentflow_core.llm.billing.errors import ModelPricingMissingError

    db, identity, user = maintenance_conversation
    captured = []
    real_wiki = sleep_time.run_sleep_time_wiki_curation
    _runtime(monkeypatch, captured)

    async def unchanged_memory(**kwargs):
        kwargs["outcome"]("unchanged")

    async def missing_pricing(**_kwargs):
        raise ModelPricingMissingError("missing/wiki-model")

    monkeypatch.setattr(sleep_time, "review_memory", unchanged_memory)
    monkeypatch.setattr(sleep_time, "run_sleep_time_wiki_curation", real_wiki)
    monkeypatch.setattr(
        "agentflow_core.utils.service_registry.ServiceRegistry.get",
        lambda *_args: SimpleNamespace(create_chat_completion=missing_pricing),
    )
    sleep_time.schedule_memory_creation(identity, user, processing_tenant)
    await captured.pop()

    assert processing_tenant in sleep_time._local.pricing_blocked_tenants
    rows = await _rows(db, identity)
    assert rows[0]["completed_seq"] == 1
    assert rows[1]["claim_token"] is None


async def test_new_turn_wakeup_survives_an_in_flight_claim(maintenance_conversation, processing_tenant, monkeypatch):
    db, identity, user = maintenance_conversation
    captured = []
    _runtime(monkeypatch, captured)
    first_started = asyncio.Event()
    release_first = asyncio.Event()
    calls = 0

    async def memory(**kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            first_started.set()
            await release_first.wait()
        kwargs["outcome"]("unchanged")

    monkeypatch.setattr(sleep_time, "review_memory", memory)
    real_claim = sleep_time.claim_maintenance

    async def memory_claim_only(conversation_id, user_id, operation, *, allow_fresh_owner_activity=False):
        if operation == "wiki":
            return None
        return await real_claim(
            conversation_id,
            user_id,
            operation,
            allow_fresh_owner_activity=allow_fresh_owner_activity,
        )

    monkeypatch.setattr(sleep_time, "claim_maintenance", memory_claim_only)

    sleep_time.schedule_memory_creation(identity, user, processing_tenant)
    first = asyncio.create_task(captured.pop())
    await first_started.wait()
    async with db.async_session_factory() as session:
        now = utc_now_aware()
        await session.execute(
            sa.text("UPDATE conversations SET next_conversation_part_seq = 4, updated_at = :now WHERE id = :id"),
            {"id": identity, "now": now},
        )
        await session.execute(
            sa.text("""
            INSERT INTO conversation_parts (id, conversation_id, part_type, seq, content)
            VALUES (:id || '-later-user', :id, 'user', 2, 'A later decision.'),
                   (:id || '-later-agent', :id, 'agent_text', 3, 'The later decision is confirmed.')
        """),
            {"id": identity},
        )
        await session.commit()

    sleep_time.schedule_memory_creation(identity, user, processing_tenant)
    await captured.pop()  # The newer task observes the older durable claim.
    release_first.set()
    await first

    assert captured, "the completing owner must preserve the newer wake-up"
    await captured.pop()
    assert calls == 2
    assert (await _rows(db, identity))[0]["completed_seq"] == 3


async def test_part_and_enrollment_epoch_defaults_share_utc_clock(maintenance_conversation):
    db, identity, _user = maintenance_conversation
    async with db.async_session_factory() as session:
        await session.execute(sa.text("SET LOCAL TIME ZONE 'Africa/Lagos'"))
        await session.execute(sa.text("DELETE FROM conversation_maintenance_epoch"))
        eligible_since = await session.scalar(
            sa.text("INSERT INTO conversation_maintenance_epoch DEFAULT VALUES RETURNING eligible_since")
        )
        utc_now = utc_now_aware()
        part_started_at = await session.scalar(
            sa.text("""INSERT INTO conversation_parts (id, conversation_id, part_type, seq, content)
                       VALUES (:part, :conversation, 'user', 2, 'Post-enrollment turn') RETURNING started_at"""),
            {"part": uuid4().hex, "conversation": identity},
        )
        assert eligible_since <= part_started_at
        assert abs((part_started_at - utc_now).total_seconds()) < 10
        await session.rollback()


async def _maintenance_state(db, identity, operation="memory"):
    async with db.async_session_factory() as session:
        result = await session.execute(
            sa.text("""
            SELECT completed_seq, claim_token, last_outcome, failure_streak, retry_not_before > now() AS backing_off
            FROM conversation_maintenance_progress WHERE conversation_id = :id AND operation = :operation
        """),
            {"id": identity, "operation": operation},
        )
        return dict(result.mappings().one())


async def _end_backoff(db, identity):
    async with db.async_session_factory() as session:
        await session.execute(
            sa.text(
                "UPDATE conversation_maintenance_progress SET retry_not_before = now() - interval '1 second' "
                "WHERE conversation_id = :id AND operation = 'memory'"
            ),
            {"id": identity},
        )
        await session.commit()


def _model_responses(monkeypatch, contents):
    llm = SimpleNamespace(
        create_chat_completion=AsyncMock(
            side_effect=[
                SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=content))])
                for content in contents
            ]
        )
    )
    monkeypatch.setattr("agentflow_core.utils.service_registry.ServiceRegistry.get", lambda *_args: llm)
    monkeypatch.setattr(
        "agentflow_core.llm.tenant_resolution.resolve_task_model",
        AsyncMock(return_value=SimpleNamespace(model="openai/gpt-4.1-mini")),
    )
    return llm


async def _run_maintenance(identity, user, tenant, captured):
    sleep_time._schedule_counter.clear()
    sleep_time.schedule_memory_creation(identity, user, tenant)
    await captured.pop()
    for continuation in captured:
        continuation.close()
    captured.clear()


def _core_add(content):
    import json

    return json.dumps(
        {
            "operations": [
                {
                    "action": "add",
                    "memory_number": None,
                    "scope": "user",
                    "agent_id": None,
                    "kind": "core",
                    "content": content,
                    "valid_until": None,
                    "set_valid_until": False,
                }
            ]
        }
    )


async def test_explicit_save_preserves_other_facts_in_the_same_review_window(
    maintenance_conversation, processing_tenant, monkeypatch
):
    from agentflow_core.bundled.tools.memory.memory_tools import save_memory
    from agentflow_core.tools.runtime_context import build_tool_runtime_context

    db, identity, user = maintenance_conversation
    captured = []
    _runtime(monkeypatch, captured)
    _no_archival_candidates(monkeypatch)
    flight = "My flight is Tuesday."
    correction = "Correction: the report is due Monday."
    preference = "Use metric units for project estimates."
    async with db.async_session_factory() as session:
        await session.execute(
            sa.text("UPDATE conversation_parts SET content=:content WHERE conversation_id=:id AND seq=0"),
            {"id": identity, "content": f"{correction} Please remember: {flight}"},
        )
        await session.execute(
            sa.text("UPDATE conversation_parts SET content='I saved your flight.' WHERE conversation_id=:id AND seq=1"),
            {"id": identity},
        )
        await session.commit()

    runtime = build_tool_runtime_context(
        call_id="save-flight", conversation_id=identity, tenant_id=processing_tenant, user_id=user
    )
    await save_memory(flight, kind="core", runtime=runtime)
    async with db.async_session_factory() as session:
        await session.execute(
            sa.text("UPDATE conversations SET next_conversation_part_seq=3 WHERE id=:id"), {"id": identity}
        )
        await session.execute(
            sa.text("""
            INSERT INTO conversation_parts (id, conversation_id, part_type, seq, content)
            VALUES (:id || '-preference', :id, 'user', 2, :preference)
        """),
            {"id": identity, "preference": preference},
        )
        await session.commit()

    # Even when the provider proposes the explicit save again, the stored facts are unique.
    operations = [json.loads(_core_add(fact))["operations"][0] for fact in (flight, correction, preference)]
    model = _model_responses(monkeypatch, [json.dumps({"operations": operations})])
    await _run_maintenance(identity, user, processing_tenant, captured)
    assert model.create_chat_completion.await_count == 1, await _maintenance_state(db, identity)
    prompt = model.create_chat_completion.await_args.kwargs["messages"][0]["content"]
    assert correction in prompt and preference in prompt and flight in prompt
    async with db.async_session_factory() as session:
        stored = await session.scalars(
            sa.text("SELECT content FROM memories WHERE owner_user_id=:user"), {"user": user}
        )
        assert sorted(stored) == sorted([flight, correction, preference])
    state = await _maintenance_state(db, identity)
    assert (state["completed_seq"], state["last_outcome"]) == (2, "updated")


@pytest.mark.parametrize(
    ("rejected_outcome", "first_response"),
    [
        ("skipped_malformed", "not json"),
        ("skipped_empty_response", ""),
        ("skipped_oversize", _core_add("Report deadline is Friday. " * 24)),
    ],
)
async def test_rejected_model_response_is_retried_after_backoff_and_then_completes(
    maintenance_conversation, processing_tenant, monkeypatch, rejected_outcome, first_response
):
    import json

    db, identity, user = maintenance_conversation
    captured = []
    _runtime(monkeypatch, captured)
    _no_archival_candidates(monkeypatch)
    if rejected_outcome == "skipped_oversize":
        # Fill the user core scope close to its token budget, so the review's one extra core row exceeds it.
        from agentflow_core.core_memory_budget import CORE_MEMORY_SCOPE_MAX_TOKENS, core_memory_scope_tokens

        filler = [f"{index}" + " cat" * 990 for index in range(5)]
        review_row = json.loads(first_response)["operations"][0]["content"]
        assert core_memory_scope_tokens(filler) <= CORE_MEMORY_SCOPE_MAX_TOKENS
        assert core_memory_scope_tokens([*filler, review_row]) > CORE_MEMORY_SCOPE_MAX_TOKENS
        for content in filler:
            await MemoryStore(db).create_memory(user, "user", None, "core", content)
    llm = _model_responses(monkeypatch, [first_response, json.dumps({"operations": []})])

    await _run_maintenance(identity, user, processing_tenant, captured)
    state = await _maintenance_state(db, identity)
    assert state["claim_token"] is None
    assert state["last_outcome"] == rejected_outcome
    assert (state["completed_seq"], state["failure_streak"], state["backing_off"]) == (-1, 1, True)

    # Inside the backoff window the slice is not claimed again.
    await _run_maintenance(identity, user, processing_tenant, captured)
    assert llm.create_chat_completion.await_count == 1

    await _end_backoff(db, identity)
    await _run_maintenance(identity, user, processing_tenant, captured)
    assert llm.create_chat_completion.await_count == 2
    state = await _maintenance_state(db, identity)
    assert state["claim_token"] is None
    assert (state["completed_seq"], state["failure_streak"], state["last_outcome"]) == (1, 0, "unchanged")


async def test_repeatedly_rejected_model_response_suspends_with_its_outcome_recorded(
    maintenance_conversation, processing_tenant, monkeypatch
):
    from agentflow_core.utils.background_retry import MAX_NO_PROGRESS_STREAK

    db, identity, user = maintenance_conversation
    captured = []
    _runtime(monkeypatch, captured)
    _no_archival_candidates(monkeypatch)
    llm = _model_responses(monkeypatch, ["not json"] * MAX_NO_PROGRESS_STREAK)

    for _ in range(MAX_NO_PROGRESS_STREAK):
        await _end_backoff(db, identity)
        await _run_maintenance(identity, user, processing_tenant, captured)
    await _end_backoff(db, identity)
    await _run_maintenance(identity, user, processing_tenant, captured)

    assert llm.create_chat_completion.await_count == MAX_NO_PROGRESS_STREAK
    state = await _maintenance_state(db, identity)
    assert state["claim_token"] is None
    assert (state["completed_seq"], state["failure_streak"], state["last_outcome"]) == (
        -1,
        MAX_NO_PROGRESS_STREAK,
        "skipped_malformed",
    )
    assert not await progress.has_claimable_maintenance(identity, user)
    assert await progress.count_suspended_operations() >= 1


@pytest.mark.parametrize(
    ("wiki_decision", "outcome", "completed"),
    [
        # A validated curator answer that changes nothing completes the wiki slice.
        pytest.param("", "wiki_skipped_empty_response", True, id="validated-no-op"),
        # An error after the paid decision call leaves the claim for reconciliation.
        pytest.param(
            '{"action": "create", "path": "../escape.md", "confidence": "high"}',
            "wiki_skipped_error",
            False,
            id="post-dispatch-error",
        ),
    ],
)
async def test_validated_wiki_no_op_completes_and_only_a_real_error_keeps_the_claim(
    maintenance_conversation, processing_tenant, monkeypatch, wiki_decision, outcome, completed
):
    import json

    db, identity, user = maintenance_conversation
    captured = []
    real_wiki = sleep_time.run_sleep_time_wiki_curation
    _runtime(monkeypatch, captured)
    monkeypatch.setattr(sleep_time, "run_sleep_time_wiki_curation", real_wiki)
    _no_archival_candidates(monkeypatch)
    llm = _model_responses(monkeypatch, [json.dumps({"operations": []}), wiki_decision])
    recorded = []
    real_increment = sleep_time.safe_increment

    def increment(metric: str, tags: list[str] | None = None, **kwargs):
        recorded.extend((metric, tag) for tag in tags or [] if tag.startswith("outcome:"))
        real_increment(metric, tags, **kwargs)

    monkeypatch.setattr(sleep_time, "safe_increment", increment)

    await _run_maintenance(identity, user, processing_tenant, captured)

    assert llm.create_chat_completion.await_count == 2
    assert ("sleep_time_wiki_curation", f"outcome:{outcome}") in recorded
    async with db.async_session_factory() as session:
        wiki = dict(
            (
                await session.execute(
                    sa.text("""
                    SELECT completed_seq, claim_token, last_outcome, application_outcome
                    FROM conversation_maintenance_progress WHERE conversation_id = :id AND operation = 'wiki'
                    """),
                    {"id": identity},
                )
            )
            .mappings()
            .one()
        )
    if completed:
        assert wiki == {
            "completed_seq": 1,
            "claim_token": None,
            "last_outcome": outcome,
            "application_outcome": None,
        }
    else:
        assert wiki["claim_token"] is not None
        assert (wiki["completed_seq"], wiki["application_outcome"]) == (-1, None)
        assert ("sleep_time_wiki_curation", "outcome:needs_reconciliation") in recorded


async def _settle_conversation(db, identity):
    async with db.async_session_factory() as session:
        await session.execute(
            sa.text("UPDATE conversations SET updated_at = now() - interval '1 hour' WHERE id = :id"), {"id": identity}
        )
        await session.commit()


async def test_recovery_resumes_a_partitioned_conversation_only_once_partitioning_is_live(
    maintenance_conversation, processing_tenant, monkeypatch
):
    from agentflow_core.workers import scheduled_job_handlers

    db, identity, user = maintenance_conversation
    partition = "scope:v1:sha256:" + "c" * 64
    async with db.async_session_factory() as session:
        await session.execute(
            sa.text("UPDATE conversations SET scope_partition_key = :partition WHERE id = :id"),
            {"id": identity, "partition": partition},
        )
        await session.commit()
    monkeypatch.setattr(progress.settings, "RUNTIME_SCOPE_PARTITIONING_ENABLED", True)
    for operation in ("memory", "wiki"):
        claim = await progress.claim_maintenance(identity, user, operation)
        assert claim is not None and claim.scope_partition_key == partition
        assert await progress.finish_maintenance(claim, completed_seq=None, outcome="paused")
    # The snapshot a request run records; the recovery run rebuilds its principal from it and must match it.
    async with db.async_session_factory() as session:
        await session.execute(
            sa.text(
                "UPDATE conversation_maintenance_progress SET runtime_scope_snapshot = CAST(:snapshot AS jsonb) "
                "WHERE conversation_id = :id"
            ),
            {
                "id": identity,
                "snapshot": json.dumps(
                    {
                        "runtime_provider": None,
                        "runtime_scope_path": [],
                        "runtime_effective_config": {},
                        "runtime_context": {},
                    }
                ),
            },
        )
        await session.commit()
    await _settle_conversation(db, identity)

    monkeypatch.setattr(progress.settings, "RUNTIME_SCOPE_PARTITIONING_ENABLED", False)
    pending = await progress.select_pending_maintenance(settle_delay_seconds=30, limit=100)
    assert identity not in {item.conversation_id for item in pending}

    monkeypatch.setattr(progress.settings, "RUNTIME_SCOPE_PARTITIONING_ENABLED", True)
    pending = await progress.select_pending_maintenance(settle_delay_seconds=30, limit=100)
    assert [item.conversation_id for item in pending].count(identity) == 1

    captured = []
    _runtime(monkeypatch, captured)
    reviewed_partitions = []

    async def unchanged(**kwargs):
        reviewed_partitions.append(kwargs["partition"].scope_partition_key)
        kwargs["outcome"]("unchanged")

    monkeypatch.setattr(sleep_time, "review_memory", unchanged)
    monkeypatch.setattr(scheduled_job_handlers.config_settings, "AGENTFLOW_SLEEP_TIME_RECOVERY_ENABLED", True)
    assert await scheduled_job_handlers.handle_sleep_time_memory_recovery(processing_tenant, {}) == {
        "scheduled": len(pending)
    }
    runs = list(captured)
    captured.clear()
    for run in runs:
        await run
    for continuation in captured:
        continuation.close()

    print("DEBUGROWS", await _rows(db, identity))
    from agentflow_core.execution.runtime_scope_snapshot import capture_current_runtime_scope_snapshot

    print("DEBUGSNAP", capture_current_runtime_scope_snapshot())
    assert reviewed_partitions == [partition]
    rows = await _rows(db, identity)
    assert [(row["operation"], row["completed_seq"], row["claim_token"]) for row in rows] == [
        ("memory", 1, None),
        ("wiki", 1, None),
    ]


async def test_pending_scan_offers_a_conversation_once_under_its_least_recently_attempted_snapshot(
    maintenance_conversation,
):
    from agentflow_core.execution.runtime_scope_snapshot import RuntimeScopeSnapshot

    db, identity, user = maintenance_conversation
    for operation in ("memory", "wiki"):
        claim = await progress.claim_maintenance(identity, user, operation)
        assert claim is not None
        assert await progress.finish_maintenance(claim, completed_seq=None, outcome="paused")
    snapshot = {
        "runtime_provider": "bridge",
        "runtime_scope_path": [],
        "runtime_effective_config": {},
        "runtime_context": {"provider": "bridge"},
    }
    async with db.async_session_factory() as session:
        await session.execute(
            sa.text("""
            UPDATE conversation_maintenance_progress
            SET runtime_scope_snapshot = CAST(:snapshot AS jsonb), updated_at = now() - interval '2 hours'
            WHERE conversation_id = :id AND operation = 'wiki'
            """),
            {"id": identity, "snapshot": json.dumps(snapshot)},
        )
        await session.commit()
    await _settle_conversation(db, identity)

    pending = [
        item
        for item in await progress.select_pending_maintenance(settle_delay_seconds=30, limit=100)
        if item.conversation_id == identity
    ]

    assert pending == [
        progress.PendingMaintenance(
            conversation_id=identity,
            user_id=user,
            agent_id=None,
            runtime_scope_snapshot=RuntimeScopeSnapshot.from_payload(snapshot),
        )
    ]
