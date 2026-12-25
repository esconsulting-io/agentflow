"""Real PostgreSQL reconciliation of interrupted maintenance claims.

These cover the parts that only a real database can prove: the token/digest
fences that make a release safe against a still-running owner, retained
application outcomes, provider evidence used only for diagnosis, retry bounds,
and that one pass costs a bounded number of statements.
"""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
import hashlib
import json
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa

from agentflow_core import maintenance_progress as progress
from agentflow_core.budget.identity import TenantShardIdentity, canonical_budget_subject_key
from agentflow_core.budget.providers import tenant_budget_context
from agentflow_core.database.base import MemoryMutationData
from agentflow_core.database.connection import get_database
from agentflow_core.database.conversation_part_read_store import ConversationPartReadStore
from agentflow_core.memory.store import MemoryStore
from agentflow_core.usage_contracts.execution_charges import BillableLineItem, ExecutionCharge
from agentflow_core.usage_contracts.llm_usage_outbox import LlmUsageOutboxPayload
from tests.fixtures.principals import canonical_test_user_id

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.usefixtures("processing_tenant")]

_TENANT_MODEL = "openai/gpt-4o-mini"


@pytest.fixture
async def reconciliation_conversation():
    db = await get_database()
    identity = uuid4().hex
    user = canonical_test_user_id(f"reconcile-{identity}")
    async with db.async_session_factory() as session:
        await session.execute(
            sa.text("""
            INSERT INTO conversations (id, owner_user_id, title, next_conversation_part_seq, origin_type)
            VALUES (:id, :user, 'reconciliation fixture', 2, 'user_chat')
        """),
            {"id": identity, "user": user},
        )
        await session.execute(
            sa.text("""
            INSERT INTO conversation_parts (id, conversation_id, part_type, seq, content)
            VALUES (:id || '-user', :id, 'user', 0, 'Ship the pricing review on Tuesday.'),
                   (:id || '-agent', :id, 'agent_text', 1, 'Noted: pricing review lands Tuesday.')
        """),
            {"id": identity},
        )
        await session.commit()
    try:
        yield db, identity, user
    finally:
        async with db.async_session_factory() as session:
            await session.execute(sa.text("DELETE FROM conversations WHERE id = :id"), {"id": identity})
            await session.commit()


async def _freeze(db, claim):
    """Run the real pre-dispatch freeze the worker performs before any provider call."""
    parts = await ConversationPartReadStore(db).get_conversation_parts(
        claim.conversation_id,
        parent_call_id=None,
        limit=1000,
        min_seq=claim.after_seq if claim.after_seq >= 0 else None,
    )
    return await progress.prepare_maintenance(
        claim, reviewed_parts=[part for part in parts if part.seq <= claim.through_seq]
    )


async def _row(db, identity, operation="memory"):
    async with db.async_session_factory() as session:
        result = await session.execute(
            sa.text("""
            SELECT completed_seq, claim_token, review_digest, application_outcome,
                   last_outcome, failure_streak,
                   retry_not_before, reconcile_attempts
            FROM conversation_maintenance_progress WHERE conversation_id = :id AND operation = :operation
        """),
            {"id": identity, "operation": operation},
        )
        return dict(result.mappings().one())


def _usage_payload(*, tenant: str, call_id: str | None, conversation_id: str | None, charged: bool) -> dict:
    """Build the retained usage event exactly as the billing layer encodes it.

    Using the production payload type is deliberate: the whole reconciliation
    correlation rests on the maintenance claim token travelling as this event's
    ``call_id``, so this fails if that field is ever dropped or renamed.
    """
    charge = _measured_charge() if charged else None
    return LlmUsageOutboxPayload(
        usage_event_key=f"llm_usage_{uuid4().hex}",
        created_at=datetime.now(timezone.utc),
        tenant_name=tenant,
        user_id=None,
        principal_type="system",
        agent_id=None,
        agent_name=None,
        conversation_id=conversation_id,
        call_id=call_id,
        provider="openai",
        model_name=_TENANT_MODEL,
        input_tokens=120 if charged else 0,
        output_tokens=40 if charged else 0,
        cached_tokens=0,
        cache_write_tokens=0,
        reasoning_tokens=0,
        input_cost_usd=Decimal("0.000018") if charged else Decimal(0),
        output_cost_usd=Decimal("0.000024") if charged else Decimal(0),
        cached_cost_usd=Decimal(0),
        cache_write_cost_usd=Decimal(0),
        total_cost_usd=Decimal("0.000042") if charged else Decimal(0),
        pricing_version="test-pricing",
        pricing_basis={},
        duration_ms=812,
        success=charged,
        error_type=None if charged else "APIConnectionError",
        metadata={},
        execution_charge=charge,
        installation_id="installation-under-test" if charged else None,
        billing_scope_id="scope-under-test" if charged else None,
        credential_version_id="credential-under-test" if charged else None,
        rate_card_id="rate_card:test-pricing" if charged else None,
    ).to_payload()


def _measured_charge() -> ExecutionCharge:
    """A measured rate-card charge; a settled attempt may not carry an estimate."""
    return ExecutionCharge(
        source="rate_card",
        source_reference="rate_card:test-pricing",
        lines=(
            BillableLineItem(
                meter="input",
                quantity=Decimal(120),
                unit="tokens",
                unit_size=Decimal(1000000),
                unit_price=Decimal("0.15"),
                amount=Decimal("0.000018"),
            ),
            BillableLineItem(
                meter="output",
                quantity=Decimal(40),
                unit="tokens",
                unit_size=Decimal(1000000),
                unit_price=Decimal("0.60"),
                amount=Decimal("0.000024"),
            ),
        ),
        total=Decimal("0.000042"),
    )


async def _record_terminal_attempt(db, *, tenant: str, phase: str, payload: dict) -> str:
    """Drive one attempt through the real evidence lifecycle to a terminal phase."""
    attempt_id = str(uuid4())
    evidence = {"dispatch_evidence": {"provider": "openai", "model_name": _TENANT_MODEL}}
    encoded = json.dumps(evidence, sort_keys=True, separators=(",", ":"))
    async with db.async_session_factory() as session:
        await session.execute(
            sa.text("""
            INSERT INTO provider_attempt_evidence (
                attempt_id, tenant_name, usage_event_key, created_at, phase, provider, model_name,
                budget_period_start, evidence, evidence_digest
            ) VALUES (
                :id, :tenant, :key, now(), 'pre_dispatch', 'openai', :model,
                date_trunc('month', now())::date, CAST(:evidence AS jsonb), :digest
            )
        """),
            {
                "id": attempt_id,
                "tenant": tenant,
                "key": payload["usage_event_key"],
                "model": _TENANT_MODEL,
                "evidence": encoded,
                "digest": hashlib.sha256(encoded.encode()).hexdigest(),
            },
        )
        # This fixture owns correlated evidence, including the real binding
        # required before any post-cutover provider attempt becomes dispatchable.
        binding = {
            "id": attempt_id,
            "tenant": tenant,
            "subject": canonical_budget_subject_key(tenant_budget_context(tenant)),
            "period": datetime.now(timezone.utc).date().replace(day=1),
            "digest": hashlib.sha256(encoded.encode()).hexdigest(),
            "shard": TenantShardIdentity.from_tenant_database(
                environment="test", tenant_database=tenant
            ).tenant_shard_key,
        }
        await session.execute(
            sa.text("""
            INSERT INTO funder_authorities (subject_key,period_start,tenant_name,environment,shard_key,generation,
                policy_digest,cap_usd,status)
            VALUES (:subject,:period,:tenant,'test',:shard,gen_random_uuid(),:digest,100000,'active')
            ON CONFLICT (subject_key,period_start) DO NOTHING
        """),
            binding,
        )
        await session.execute(
            sa.text("""
            INSERT INTO funder_attempt_bindings
                (attempt_id,subject_key,period_start,generation,evidence_digest,ceiling_usd)
            SELECT :id,subject_key,period_start,generation,:digest,1 FROM funder_authorities
            WHERE subject_key=:subject AND period_start=:period
        """),
            binding,
        )
        for next_phase, next_payload in (("dispatchable", {}), (phase, payload)):
            await session.execute(
                sa.text(
                    "INSERT INTO provider_attempt_transitions(attempt_id, phase, payload) "
                    "VALUES (:id, :phase, CAST(:payload AS jsonb))"
                ),
                {"id": attempt_id, "phase": next_phase, "payload": json.dumps(next_payload)},
            )
            await session.execute(
                sa.text("UPDATE provider_attempt_evidence SET phase = :phase WHERE attempt_id = :id"),
                {"id": attempt_id, "phase": next_phase},
            )
        await session.commit()
    return attempt_id


async def test_claim_interrupted_before_its_freeze_is_released_and_backed_off(reconciliation_conversation):
    """A killed worker between claiming and freezing leaves work retryable, not stranded.

    The fixture never calls ``abandon_maintenance``, which is what makes this
    the residue case: a live coroutine would have handed the claim back itself.
    Only a process that died between the claim commit and the freeze commit can
    reach the reconciler in this state, and without this release nothing frees
    it, because the design refuses lease expiry.
    """
    db, identity, user = reconciliation_conversation
    claim = await progress.claim_maintenance(identity, user, "memory")
    assert claim is not None

    report = await progress.reconcile_maintenance_claims("tenant-under-test")

    assert (report.scanned, report.released_undispatched, report.unresolved) == (1, 1, 0)
    row = await _row(db, identity)
    assert row["claim_token"] is None
    assert row["completed_seq"] == -1
    assert row["last_outcome"] == "reconciled_undispatched"
    assert row["failure_streak"] == 1
    assert row["retry_not_before"] is not None


async def test_frozen_claim_without_correlatable_evidence_stays_claimed(reconciliation_conversation):
    """The containment contract: no proof means no release and no completion."""
    db, identity, user = reconciliation_conversation
    claim = await progress.claim_maintenance(identity, user, "memory")
    assert claim is not None
    await _freeze(db, claim)

    report = await progress.reconcile_maintenance_claims("tenant-under-test")

    assert report.released_undispatched == 0
    assert report.completed_applied == 0
    assert report.unresolved == 1
    row = await _row(db, identity)
    assert row["claim_token"] == claim.token
    assert row["completed_seq"] == -1
    assert row["reconcile_attempts"] == 1


async def test_provider_settlement_then_crash_before_application_stays_parked(
    reconciliation_conversation, processing_tenant
):
    """Settlement proves spend, not that a memory/Wiki effect or no-op committed."""
    db, identity, user = reconciliation_conversation
    claim = await progress.claim_maintenance(identity, user, "memory")
    assert claim is not None
    await _freeze(db, claim)
    await _record_terminal_attempt(
        db,
        tenant=processing_tenant,
        phase="settled",
        payload=_usage_payload(
            tenant=processing_tenant, call_id=str(claim.token), conversation_id=identity, charged=True
        ),
    )

    report = await progress.reconcile_maintenance_claims("tenant-under-test")

    assert report.completed_applied == 0
    row = await _row(db, identity)
    assert row["claim_token"] == claim.token
    assert row["completed_seq"] == -1
    assert row["application_outcome"] is None
    assert row["reconcile_attempts"] == 1


@pytest.mark.parametrize(
    ("operation", "outcome"),
    [
        ("memory", "unchanged"),
        ("wiki", "wiki_unchanged"),
        ("wiki", "wiki_skipped_low_confidence"),
    ],
)
async def test_retained_validated_noop_then_crash_completes_without_replay(
    reconciliation_conversation, operation, outcome
):
    """A validated no-op marker is sufficient; no provider redispatch is needed."""
    db, identity, user = reconciliation_conversation
    claim = await progress.claim_maintenance(identity, user, operation)
    assert claim is not None
    frozen = await _freeze(db, claim)
    assert await progress.record_maintenance_application(frozen, outcome=outcome)

    parked = await _row(db, identity, operation)
    assert parked["claim_token"] == claim.token
    assert parked["completed_seq"] == -1
    assert parked["application_outcome"] == outcome

    report = await progress.reconcile_maintenance_claims("tenant-under-test")

    assert report.completed_applied == 1
    row = await _row(db, identity, operation)
    assert row["claim_token"] is None
    assert row["completed_seq"] == frozen.through_seq
    assert row["last_outcome"] == outcome
    assert row["application_outcome"] is None


async def test_memory_effect_and_application_evidence_commit_before_cursor_completion(reconciliation_conversation):
    """The Memory rows and claim evidence share one transaction."""
    db, identity, user = reconciliation_conversation
    claim = await progress.claim_maintenance(identity, user, "memory")
    assert claim is not None
    frozen = await _freeze(db, claim)
    content = f"Pricing review {identity} ships Tuesday."

    async def record_application(session) -> None:
        await progress.record_maintenance_application_in_session(session, frozen, outcome="updated")

    result = await MemoryStore(db).apply_memory_operations(
        user,
        [MemoryMutationData(action="add", scope="user", kind="core", content=content)],
        on_applied=record_application,
    )

    assert len(result.rows) == 1
    parked = await _row(db, identity)
    assert parked["completed_seq"] == -1
    assert parked["application_outcome"] == "updated"

    report = await progress.reconcile_maintenance_claims("tenant-under-test")

    assert report.completed_applied == 1
    row = await _row(db, identity)
    assert row["completed_seq"] == frozen.through_seq
    assert row["application_outcome"] is None
    async with db.async_session_factory() as session:
        count = await session.scalar(
            sa.text("SELECT count(*) FROM memories WHERE owner_user_id = :user AND content = :content"),
            {"user": user, "content": content},
        )
    assert count == 1


async def test_wiki_effect_and_application_evidence_commit_before_cursor_completion(reconciliation_conversation):
    """The Wiki row and its claim evidence share one transaction."""
    from agentflow_core.execution.runtime_partition import PersonalScopePartition
    from agentflow_core.wiki.wiki_service import get_wiki_page, upsert_wiki_page

    db, identity, user = reconciliation_conversation
    claim = await progress.claim_maintenance(identity, user, "wiki")
    assert claim is not None
    frozen = await _freeze(db, claim)

    path = f"projects/reconciliation-{identity}.md"
    await upsert_wiki_page(
        user,
        path,
        "# Reconciliation\n\nThe durable effect committed.",
        expected_updated_at=None,
        maintenance_claim=frozen,
        partition=PersonalScopePartition(None),
    )

    assert (await get_wiki_page(user, path, partition=PersonalScopePartition(None))) is not None
    parked = await _row(db, identity, "wiki")
    assert parked["completed_seq"] == -1
    assert parked["application_outcome"] == "wiki_updated"

    report = await progress.reconcile_maintenance_claims("tenant-under-test")

    assert report.completed_applied == 1
    row = await _row(db, identity, "wiki")
    assert row["completed_seq"] == frozen.through_seq
    assert row["application_outcome"] is None


async def test_wiki_effect_rolls_back_when_conversation_moves_partitions(reconciliation_conversation, monkeypatch):
    """A stale maintenance claim cannot write conversation content into its former partition."""
    from agentflow_core.execution.runtime_partition import PersonalScopePartition
    from agentflow_core.wiki.wiki_service import get_wiki_page, upsert_wiki_page

    db, identity, user = reconciliation_conversation
    downtown = "scope:v1:sha256:" + "a" * 64
    airport = "scope:v1:sha256:" + "b" * 64
    async with db.async_session_factory() as session:
        await session.execute(
            sa.text("UPDATE conversations SET scope_partition_key = :partition WHERE id = :id"),
            {"id": identity, "partition": downtown},
        )
        await session.commit()

    monkeypatch.setattr(progress.settings, "RUNTIME_SCOPE_PARTITIONING_ENABLED", True)
    claim = await progress.claim_maintenance(identity, user, "wiki")
    assert claim is not None
    frozen = await _freeze(db, claim)

    async with db.async_session_factory() as session:
        await session.execute(
            sa.text("UPDATE conversations SET scope_partition_key = :partition WHERE id = :id"),
            {"id": identity, "partition": airport},
        )
        await session.commit()

    path = f"projects/stale-partition-{identity}.md"
    former_partition = PersonalScopePartition(downtown)
    with pytest.raises(RuntimeError, match="lost its claim fence"):
        await upsert_wiki_page(
            user,
            path,
            "# Stale scope\n\nThis must roll back.",
            expected_updated_at=None,
            maintenance_claim=frozen,
            partition=former_partition,
        )

    assert await get_wiki_page(user, path, partition=former_partition) is None
    assert (await _row(db, identity, "wiki"))["application_outcome"] is None


async def test_settled_evidence_for_another_conversation_never_completes_this_claim(
    reconciliation_conversation, processing_tenant
):
    """A token whose outcome names a different conversation is not proof for this one."""
    db, identity, user = reconciliation_conversation
    claim = await progress.claim_maintenance(identity, user, "memory")
    assert claim is not None
    await _freeze(db, claim)
    await _record_terminal_attempt(
        db,
        tenant=processing_tenant,
        phase="settled",
        payload=_usage_payload(
            tenant=processing_tenant,
            call_id=str(claim.token),
            conversation_id="a-different-conversation",
            charged=True,
        ),
    )

    report = await progress.reconcile_maintenance_claims("tenant-under-test")

    assert report.completed_applied == 0
    assert (await _row(db, identity))["claim_token"] == claim.token


async def test_rejected_only_evidence_leaves_the_claim_parked(reconciliation_conversation, processing_tenant):
    """A no-spend rejection cannot prove a sibling retry attempt was not dispatched."""
    db, identity, user = reconciliation_conversation
    claim = await progress.claim_maintenance(identity, user, "memory")
    assert claim is not None
    await _freeze(db, claim)
    await _record_terminal_attempt(
        db,
        tenant=processing_tenant,
        phase="rejected",
        payload=_usage_payload(
            tenant=processing_tenant, call_id=str(claim.token), conversation_id=identity, charged=False
        ),
    )

    report = await progress.reconcile_maintenance_claims("tenant-under-test")

    assert (report.released_undispatched, report.completed_applied) == (0, 0)
    assert (await _row(db, identity))["claim_token"] == claim.token


async def test_release_loses_the_fence_to_an_owner_that_froze_its_review(reconciliation_conversation):
    """The owner is alive after all: its freeze must win and keep the claim.

    Without the ``review_digest IS NULL`` recheck inside the release statement,
    a claim whose provider call is already in flight would be handed to another
    worker and paid for twice.
    """
    db, identity, user = reconciliation_conversation
    claim = await progress.claim_maintenance(identity, user, "memory")
    assert claim is not None
    stale = await progress.load_parked_claims(limit=10)
    parked = next(item for item in stale if item.operation == "memory")
    assert parked.review_digest is None

    await _freeze(db, claim)
    released = await progress.release_undispatched_claims([parked])

    assert released == 0
    row = await _row(db, identity)
    assert row["claim_token"] == claim.token
    assert row["review_digest"] is not None


async def _clear_backoff(db, identity):
    async with db.async_session_factory() as session:
        await session.execute(
            sa.text(
                "UPDATE conversation_maintenance_progress SET retry_not_before = NULL "
                "WHERE conversation_id = :id AND operation = 'memory'"
            ),
            {"id": identity},
        )
        await session.commit()


async def _put_down(claim, *, route: str, outcome: str) -> bool:
    """Release a claim the way production does for *outcome*."""
    if route == "abandon":
        return await progress.abandon_maintenance(claim, outcome=outcome)
    return await progress.finish_maintenance(claim, completed_seq=None, outcome=outcome)


@pytest.mark.parametrize("route", ["abandon", "finish"])
async def test_repeated_failures_back_off_and_then_stop_admitting_the_operation(
    reconciliation_conversation, route: str
):
    """A recurring failure must stop re-paying on every conversation event.

    Both routes that put a claim down without advancing it are covered, because
    both must charge the same budget. ``preparation_error`` and
    ``pricing_missing`` reach ``abandon_maintenance`` in the live code, so an
    accounting rule that lived only in ``finish_maintenance`` would leave the
    most common recurring failure spinning without a backoff at all.
    """
    db, identity, user = reconciliation_conversation
    for expected_streak in range(1, progress.MAX_NO_PROGRESS_STREAK + 1):
        await _clear_backoff(db, identity)
        claim = await progress.claim_maintenance(identity, user, "memory")
        assert claim is not None, f"claim {expected_streak} must still be admitted"
        assert await _put_down(claim, route=route, outcome="preparation_error")
        row = await _row(db, identity)
        assert row["failure_streak"] == expected_streak
        assert row["retry_not_before"] is not None

    await _clear_backoff(db, identity)
    assert await progress.claim_maintenance(identity, user, "memory") is None
    assert await progress.count_suspended_operations() == 1


@pytest.mark.parametrize("route", ["abandon", "finish"])
async def test_backoff_defers_the_next_claim_until_its_retry_time(reconciliation_conversation, route: str):
    db, identity, user = reconciliation_conversation
    claim = await progress.claim_maintenance(identity, user, "memory")
    assert claim is not None
    assert await _put_down(claim, route=route, outcome="preparation_error")

    assert await progress.claim_maintenance(identity, user, "memory") is None


async def test_abandoning_a_frozen_claim_still_consumes_the_retry_bound(reconciliation_conversation):
    """A pre-dispatch release after the freeze is still a failure, not progress.

    This is the shape the base added: a known failure arriving after the review
    digest was frozen but before any provider dispatch releases the exact token.
    It moves no cursor and it will recur, so it must back off like any other
    failure — and it must clear the digest along with the token, or a reclaim
    would inherit a frozen interval it never reviewed.
    """
    db, identity, user = reconciliation_conversation
    claim = await progress.claim_maintenance(identity, user, "memory")
    assert claim is not None
    frozen = await _freeze(db, claim)
    assert (await _row(db, identity))["review_digest"] is not None

    assert await progress.abandon_maintenance(frozen, outcome="preparation_error")

    row = await _row(db, identity)
    assert (row["claim_token"], row["review_digest"], row["completed_seq"]) == (None, None, -1)
    assert row["failure_streak"] == 1
    assert row["retry_not_before"] is not None


@pytest.mark.parametrize(
    "outcome", ["insufficient_content", "cancelled_before_dispatch", "claim_acquisition_interrupted"]
)
async def test_benign_no_progress_outcome_does_not_consume_the_retry_bound(reconciliation_conversation, outcome: str):
    """Short conversations and graceful drains must not suspend a healthy operation.

    A rollout cancels in-flight maintenance on every deploy. Charging that to
    the failure budget would suspend every busy conversation after eight
    uneventful restarts, which is a worse outage than the one being bounded.
    """
    db, identity, user = reconciliation_conversation
    route = "finish" if outcome == "insufficient_content" else "abandon"
    for _ in range(3):
        claim = await progress.claim_maintenance(identity, user, "memory")
        assert claim is not None, "a benign outcome must never impose a backoff"
        assert await _put_down(claim, route=route, outcome=outcome)
    row = await _row(db, identity)
    assert row["failure_streak"] == 0
    assert row["retry_not_before"] is None


async def test_claimable_work_check_agrees_with_what_can_actually_be_claimed(reconciliation_conversation):
    """The post-run wake-up check must not promise work the admission bounds refuse.

    ``has_claimable_maintenance`` decides whether a finished run reschedules
    itself so a newer turn cannot lose its wake-up behind an older claim. If it
    ignored the no-progress bounds it would keep re-waking a suspended
    operation that ``claim_maintenance`` then declines, every single turn.
    """
    db, identity, user = reconciliation_conversation
    # Enrolment happens on the first claim, so start by taking and cleanly
    # handing back a claim: source is unprocessed and nothing is backed off.
    claim = await progress.claim_maintenance(identity, user, "memory")
    assert claim is not None
    assert await progress.abandon_maintenance(claim, outcome="cancelled_before_dispatch")
    assert await progress.has_claimable_maintenance(identity, user) is True

    claim = await progress.claim_maintenance(identity, user, "memory")
    assert claim is not None
    assert await progress.abandon_maintenance(claim, outcome="preparation_error")

    # Backed off: source is still unprocessed, but nothing may claim it yet.
    assert await progress.claim_maintenance(identity, user, "memory") is None
    assert await progress.has_claimable_maintenance(identity, user) is False

    await _clear_backoff(db, identity)
    assert await progress.has_claimable_maintenance(identity, user) is True


async def test_completion_resets_a_failure_streak(reconciliation_conversation):
    db, identity, user = reconciliation_conversation
    claim = await progress.claim_maintenance(identity, user, "memory")
    assert claim is not None
    assert await progress.abandon_maintenance(claim, outcome="preparation_error")
    await _clear_backoff(db, identity)
    claim = await progress.claim_maintenance(identity, user, "memory")
    assert claim is not None
    frozen = await _freeze(db, claim)
    assert await progress.record_maintenance_application(frozen, outcome="updated")
    assert await progress.finish_maintenance(frozen, completed_seq=frozen.through_seq, outcome="updated")

    row = await _row(db, identity)
    assert (row["failure_streak"], row["retry_not_before"], row["completed_seq"]) == (0, None, frozen.through_seq)


@pytest.mark.parametrize("conversation_count", [1, 6])
async def test_reconciliation_statement_count_is_independent_of_parked_claim_count(conversation_count):
    """One pass must not cost more statements as more claims pile up."""
    db = await get_database()
    identities = []
    async with db.async_session_factory() as session:
        for _ in range(conversation_count):
            identity = uuid4().hex
            user = canonical_test_user_id(f"bounded-{identity}")
            identities.append(identity)
            await session.execute(
                sa.text("""
                INSERT INTO conversations (id, owner_user_id, title, next_conversation_part_seq, origin_type)
                VALUES (:id, :user, 'bounded fixture', 2, 'user_chat')
            """),
                {"id": identity, "user": user},
            )
            await session.execute(
                sa.text("""
                INSERT INTO conversation_parts (id, conversation_id, part_type, seq, content)
                VALUES (:id || '-user', :id, 'user', 0, 'first'), (:id || '-agent', :id, 'agent_text', 1, 'second')
            """),
                {"id": identity},
            )
        await session.commit()
    try:
        for identity in identities:
            user = canonical_test_user_id(f"bounded-{identity}")
            for operation in ("memory", "wiki"):
                claim = await progress.claim_maintenance(identity, user, operation)
                assert claim is not None
                await _freeze(db, claim)

        statements: list[str] = []

        def count(_connection, _cursor, statement, _parameters, _context, _executemany):
            statements.append(statement)

        sa.event.listen(db.engine.sync_engine, "before_cursor_execute", count)
        try:
            report = await progress.reconcile_maintenance_claims("tenant-under-test")
        finally:
            sa.event.remove(db.engine.sync_engine, "before_cursor_execute", count)

        assert report.unresolved == conversation_count * 2
        # load claims, correlate evidence, record observations, count suspended.
        assert len(statements) == 4
    finally:
        async with db.async_session_factory() as session:
            await session.execute(
                sa.text("DELETE FROM conversations WHERE id = ANY(CAST(:ids AS text[]))"), {"ids": identities}
            )
            await session.commit()


async def test_stuck_claim_is_reported_after_repeated_unresolved_observations(reconciliation_conversation):
    """ "Parked forever" must become visible without ever authorizing a takeover."""
    db, identity, user = reconciliation_conversation
    claim = await progress.claim_maintenance(identity, user, "memory")
    assert claim is not None
    await _freeze(db, claim)

    for _ in range(progress.STUCK_CLAIM_OBSERVATIONS - 1):
        assert (await progress.reconcile_maintenance_claims("tenant-under-test")).stuck == ()
    report = await progress.reconcile_maintenance_claims("tenant-under-test")

    stuck = {item.operation: item for item in report.stuck}
    assert stuck["memory"].reconcile_attempts == progress.STUCK_CLAIM_OBSERVATIONS
    assert stuck["memory"].token == claim.token
    assert isinstance(stuck["memory"].token, UUID)
    assert (await _row(db, identity))["claim_token"] == claim.token


async def test_bounded_scan_reaches_a_newly_parked_claim_ahead_of_repeatedly_unresolved_ones(
    reconciliation_conversation,
):
    """A permanently unresolvable claim must not own the head of every bounded batch.

    Scanning by park time alone starves new work. ``record_unresolved_claims``
    deliberately never touches ``updated_at`` — it is operator-facing evidence of
    when a claim was parked — so a claim that no recorded evidence can ever
    resolve (the expected steady state once the stale-dispatch reaper settles an
    abandoned attempt with ``call_id = NULL``) keeps the oldest park time forever
    and fills every ``batch_limit`` pass ahead of claims parked later, including
    the cheap release-undispatched case this job exists to handle.
    """
    db, stale_identity, stale_user = reconciliation_conversation
    for operation in ("memory", "wiki"):
        stale_claim = await progress.claim_maintenance(stale_identity, stale_user, operation)
        assert stale_claim is not None
        await _freeze(db, stale_claim)
    async with db.async_session_factory() as session:
        # Park time is exactly what the starving order read, so make these rows
        # unambiguously older than the claim parked below.
        await session.execute(
            sa.text(
                "UPDATE conversation_maintenance_progress SET updated_at = now() - interval '1 hour' "
                "WHERE conversation_id = :id"
            ),
            {"id": stale_identity},
        )
        await session.commit()
    for _ in range(progress.STUCK_CLAIM_OBSERVATIONS):
        assert (await progress.reconcile_maintenance_claims("tenant-under-test")).unresolved == 2
    assert (await _row(db, stale_identity))["reconcile_attempts"] == progress.STUCK_CLAIM_OBSERVATIONS

    fresh_identity = uuid4().hex
    fresh_user = canonical_test_user_id(f"reconcile-fresh-{fresh_identity}")
    try:
        async with db.async_session_factory() as session:
            await session.execute(
                sa.text("""
                INSERT INTO conversations (id, owner_user_id, title, next_conversation_part_seq, origin_type)
                VALUES (:id, :user, 'newly parked fixture', 2, 'user_chat')
            """),
                {"id": fresh_identity, "user": fresh_user},
            )
            await session.execute(
                sa.text("""
                INSERT INTO conversation_parts (id, conversation_id, part_type, seq, content)
                VALUES (:id || '-user', :id, 'user', 0, 'first'), (:id || '-agent', :id, 'agent_text', 1, 'second')
            """),
                {"id": fresh_identity},
            )
            await session.commit()
        assert await progress.claim_maintenance(fresh_identity, fresh_user, "memory") is not None

        batch = await progress.load_parked_claims(limit=2)

        assert len(batch) == 2
        assert (batch[0].conversation_id, batch[0].operation) == (fresh_identity, "memory")
        assert batch[0].reconcile_attempts == 0
        assert batch[0].review_digest is None, "the starved claim is the provably releasable one"
        # Sorting the stuck claims last must not drop them out of the scan: they
        # are still observed, still counted, and still reported.
        full = await progress.load_parked_claims(limit=10)
        assert [(item.conversation_id, item.operation) for item in full] == [
            (fresh_identity, "memory"),
            (stale_identity, "memory"),
            (stale_identity, "wiki"),
        ]
    finally:
        async with db.async_session_factory() as session:
            await session.execute(sa.text("DELETE FROM conversations WHERE id = :id"), {"id": fresh_identity})
            await session.commit()
