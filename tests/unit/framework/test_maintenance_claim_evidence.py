"""Evidence rules that decide an interrupted maintenance claim.

The classifier is the whole safety contract of claim reconciliation: it may release a claim
only with proof that no provider call was dispatched, and complete an interval
only with proof that one settled. It sees strictly less than the running
operation does — the in-process ``provider_dispatch_started`` flag dies with its
coroutine — so it is deliberately stricter, and never reads provider settlement
as proof that an application effect committed. PostgreSQL fencing, statement
counts and the retry bounds are proved against a real database in
``tests/integration/test_maintenance_claim_reconciliation.py``.
"""

from __future__ import annotations

from dataclasses import replace
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import UUID, uuid4

import pytest

from framework.database.base import ConversationPartData
from framework.memory import sleep_time
from framework.memory.maintenance_progress import (
    ClaimEvidence,
    MaintenanceClaim,
    MaintenanceReconciliation,
    Operation,
    ParkedClaim,
    classify_parked_claim,
)
from framework.workers.scheduled_job_handlers import (
    _positive_int_config,
    handle_sleep_time_maintenance_reconciliation,
)
from tests.fixtures.tenant_model_policy import platform_model_policy, use_tenant_model_policy

pytestmark = [pytest.mark.unit]


@pytest.fixture(autouse=True)
def _tenant_model_policy(monkeypatch: pytest.MonkeyPatch) -> None:
    use_tenant_model_policy(monkeypatch, platform_model_policy(enabled={"openai/gpt-5.4-mini"}), tenant_id="tenant-a")


def _claim(
    *,
    review_digest: str | None,
    application_outcome: str | None = None,
    user_id: str | None = "user-1",
    scope_partition_key: str | None = None,
) -> ParkedClaim:
    return ParkedClaim(
        conversation_id="conversation-1",
        operation="memory",
        token=UUID("11111111-1111-4111-8111-111111111111"),
        structural_version=3,
        completed_seq=4,
        claimed_through_seq=9,
        review_digest=review_digest,
        application_outcome=application_outcome,
        reconcile_attempts=0,
        user_id=user_id,
        scope_partition_key=scope_partition_key,
    )


def test_claim_interrupted_before_its_review_was_frozen_is_released_for_retry():
    """A NULL digest under a live token still proves that token never dispatched.

    Abandonment clears token and digest in one statement, so this pairing cannot
    be the residue of a release; it can only be an owner that never reached the
    freeze. The in-process paths now hand back every such claim they can, so
    what reaches the classifier is a killed process — which nothing else frees.
    """
    assert classify_parked_claim(_claim(review_digest=None), ClaimEvidence()) == "release_undispatched"


def test_provider_settlement_without_application_evidence_stays_parked():
    claim = _claim(review_digest="a" * 64)
    assert classify_parked_claim(claim, ClaimEvidence(settled=1)) == "unresolved"


@pytest.mark.parametrize(
    ("operation", "outcome"),
    [("memory", "updated"), ("memory", "unchanged"), ("wiki", "wiki_updated"), ("wiki", "wiki_unchanged")],
)
def test_retained_application_evidence_completes_without_replaying(operation: Operation, outcome: str):
    claim = _claim(review_digest="a" * 64, application_outcome=outcome)
    claim = replace(claim, operation=operation)
    assert classify_parked_claim(claim, ClaimEvidence()) == "complete_applied"


@pytest.mark.parametrize(
    ("evidence", "reason"),
    [
        (ClaimEvidence(), "no correlatable terminal outcome exists"),
        (ClaimEvidence(rejected=2), "a no-spend rejection cannot prove every attempt was rejected"),
        (ClaimEvidence(settled=1, foreign_conversation=True), "evidence names another conversation"),
    ],
)
def test_frozen_claim_stays_parked_without_proof(evidence: ClaimEvidence, reason: str):
    """Absent, partial or foreign evidence must never release or complete a claim.

    A frozen digest is not itself evidence of dispatch. Such a claim may have
    died after the freeze but before dispatch — a state the running operation
    would have released itself — or after dispatching. Durable state cannot
    separate them, so both stay claimed.
    """
    assert classify_parked_claim(_claim(review_digest="b" * 64), evidence) == "unresolved", reason


@pytest.mark.parametrize("evidence", [ClaimEvidence(settled=1), ClaimEvidence(rejected=1)])
def test_unfrozen_claim_with_dispatch_evidence_is_a_contradiction_and_stays_parked(evidence: ClaimEvidence):
    """A dispatch cannot precede the freeze that commits before it.

    The ordering assumption that licenses ``release_undispatched`` is violated,
    so the proof is void and the claim must not be released.
    """
    assert classify_parked_claim(_claim(review_digest=None), evidence) == "unresolved"


def test_parked_claim_without_a_conversation_owner_cannot_form_a_completion():
    with pytest.raises(ValueError, match="without a conversation owner"):
        _claim(review_digest="c" * 64, user_id=None).to_claim()


def test_parked_claim_recovery_preserves_the_exact_scope_partition():
    partition = "scope:v1:sha256:" + "a" * 64

    recovered = _claim(review_digest="c" * 64, scope_partition_key=partition).to_claim()

    assert recovered.scope_partition_key == partition


def test_parked_claim_builds_the_token_fenced_completion_claim():
    """The completion must reuse the recorded token, cursor and frozen digest."""
    claim = _claim(review_digest="d" * 64).to_claim()
    assert (claim.token, claim.after_seq, claim.through_seq, claim.review_digest) == (
        UUID("11111111-1111-4111-8111-111111111111"),
        4,
        9,
        "d" * 64,
    )


async def test_disabled_switch_reconciles_nothing_and_touches_no_claim():
    with (
        patch("config.settings.AGENTFLOW_SLEEP_TIME_RECONCILIATION_ENABLED", False),
        patch(
            "framework.memory.maintenance_progress.reconcile_maintenance_claims", new_callable=AsyncMock
        ) as reconcile,
    ):
        result = await handle_sleep_time_maintenance_reconciliation("tenant-a", {})
    reconcile.assert_not_awaited()
    assert result == MaintenanceReconciliation().to_result()


async def test_enabled_switch_passes_validated_bounds_to_the_reconciliation_pass():
    with (
        patch("config.settings.AGENTFLOW_SLEEP_TIME_RECONCILIATION_ENABLED", True),
        patch(
            "framework.memory.maintenance_progress.reconcile_maintenance_claims", new_callable=AsyncMock
        ) as reconcile,
    ):
        reconcile.return_value = MaintenanceReconciliation(scanned=2, released_undispatched=1)
        result = await handle_sleep_time_maintenance_reconciliation(
            "tenant-a", {"batch_limit": 5, "completion_limit": 2}
        )
    reconcile.assert_awaited_once_with("tenant-a", batch_limit=5, completion_limit=2)
    assert result["scanned"] == 2
    assert result["released_undispatched"] == 1


@pytest.mark.parametrize("value", [0, -1, True, 1.5, "10"])
async def test_reconciliation_bounds_reject_a_non_positive_integer(value: object):
    with pytest.raises(ValueError, match="batch_limit must be a positive integer"):
        _positive_int_config({"batch_limit": value}, "batch_limit", 100)


def test_reconciliation_report_counts_every_disposition_it_records():
    """Operators alert on this dict; a silently dropped disposition hides spend risk."""
    report = MaintenanceReconciliation(
        scanned=6,
        released_undispatched=2,
        completed_applied=1,
        completion_rejected=1,
        completion_deferred=1,
        unresolved=3,
        suspended_operations=4,
        stuck=(),
    )
    assert report.to_result() == {
        "scanned": 6,
        "released_undispatched": 2,
        "completed_applied": 1,
        "completion_rejected": 1,
        "completion_deferred": 1,
        "unresolved": 3,
        "suspended_operations": 4,
        "stuck": 0,
    }


def test_claim_evidence_defaults_to_no_proof():
    """A token with no correlated row must not look like a settled call."""
    assert (ClaimEvidence().settled, ClaimEvidence().rejected, ClaimEvidence().foreign_conversation) == (0, 0, False)
    assert classify_parked_claim(_claim(review_digest=uuid4().hex * 2), ClaimEvidence()) == "unresolved"


async def test_no_paid_provider_call_is_dispatched_before_the_review_digest_is_frozen(monkeypatch):
    """The digest freeze must commit before the first paid call of an operation.

    ``release_undispatched`` reads a NULL digest under a live token as proof
    that nothing was billed. That holds only while every paid call in
    ``schedule_memory_creation`` sits strictly after ``prepare_maintenance``.
    Hoisting archival candidate selection (a real embedding call) above the
    freeze would silently make the reconciliation job re-run work the tenant
    already paid for.

    That the in-process dispatch flag arms no later than the first paid call is
    a separate guarantee, asserted through its effect in the two tests below;
    it cannot be observed here, because ``_select_archival_candidates`` invokes
    the embedder callback through a wrapper of its own whether or not the outer
    flag is threaded to it.

    Mocks sit only on the two provider boundaries — ``embed_memory_query`` and
    ``create_chat_completion`` — plus persistence. ``_select_archival_candidates``
    deliberately runs for real, because stubbing it is exactly what blinds the
    claim crash-boundary test to the embedding dispatch.
    """
    events: list[str] = []
    conversation_id = "conv-digest-freeze"
    tenant_id = "tenant-digest-freeze"
    scheduled: list = []
    chat_dispatch_hooks: list = []

    async def _prepare(claim, *, reviewed_parts):  # noqa: ARG001 — the freeze commits the digest here
        events.append("prepare_maintenance")
        return claim

    async def _embed_memory_query(query, *, model, on_provider_dispatch=None):  # noqa: ARG001 — paid provider boundary
        # The real embedder arms the callback immediately before handing the
        # request to the provider; mirror that so the recorded order is honest.
        if on_provider_dispatch is not None:
            on_provider_dispatch()
        events.append("embed_memory_query")
        return [0.0] * 8

    async def _create_chat_completion(**kwargs):
        chat_dispatch_hooks.append(kwargs.get("_on_provider_dispatch"))
        events.append("create_chat_completion")
        content = json.dumps({"operations": []})
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=content))])

    async def _claim(conversation, user, operation, *, allow_fresh_owner_activity=False):
        assert isinstance(allow_fresh_owner_activity, bool)
        # Claim only the memory operation so the recorded sequence describes
        # exactly one maintenance operation's dispatch order.
        if operation != "memory":
            return None
        return MaintenanceClaim(
            conversation_id=conversation,
            operation=operation,
            token=uuid4(),
            structural_version=0,
            after_seq=-1,
            through_seq=999999,
            user_id=user,
            review_digest=None,
        )

    async def _finish(claim, *, completed_seq, outcome):  # noqa: ARG001
        return True

    async def _abandon(claim, *, outcome):  # noqa: ARG001 — a release here would mean the run failed early
        events.append(f"abandon:{outcome}")
        return True

    parts = [
        ConversationPartData(
            id=f"review_part_{seq}",
            conversation_id=conversation_id,
            part_type="user" if seq % 2 == 0 else "agent_text",
            content=f"msg {seq}",
            seq=seq,
        )
        for seq in range(4)
    ]
    fake_db = SimpleNamespace(get_conversation_parts=AsyncMock(return_value=parts))

    monkeypatch.setattr(sleep_time.settings, "AGENTFLOW_SLEEP_TIME_ENABLED", True)
    monkeypatch.setattr(sleep_time, "_schedule_counter", {})
    monkeypatch.setattr(sleep_time, "fire_and_forget", lambda coro, **_kwargs: scheduled.append(coro))
    monkeypatch.setattr(sleep_time.asyncio, "sleep", AsyncMock(return_value=None))
    monkeypatch.setattr(sleep_time, "_get_redis", AsyncMock(return_value=None))
    monkeypatch.setattr(sleep_time, "_memory_enabled", AsyncMock(return_value=True))
    monkeypatch.setattr(sleep_time, "get_tenant_id", lambda: tenant_id)
    monkeypatch.setattr(sleep_time, "validate_memory_embedding_pricing", AsyncMock(return_value=None))
    monkeypatch.setattr(sleep_time, "claim_maintenance", _claim)
    monkeypatch.setattr(sleep_time, "prepare_maintenance", _prepare)
    monkeypatch.setattr(sleep_time, "finish_maintenance", _finish)
    monkeypatch.setattr(sleep_time, "abandon_maintenance_safely", _abandon)
    monkeypatch.setattr(sleep_time, "has_claimable_maintenance", AsyncMock(return_value=False))
    monkeypatch.setattr("framework.memory.embedding.embed_memory_query", _embed_memory_query)
    monkeypatch.setattr("framework.memory.memory_service.list_core_memories", AsyncMock(return_value=[]))
    monkeypatch.setattr("framework.memory.memory_service.select_archival_candidates", AsyncMock(return_value=[]))
    monkeypatch.setattr("framework.memory.memory_service.apply_memory_operations", AsyncMock(return_value=None))
    monkeypatch.setattr("framework.context.tool_context.set_full_context", lambda **_kwargs: None)
    monkeypatch.setattr("framework.context.tool_context.build_internal_proxy_principal", lambda **_kwargs: object())
    monkeypatch.setattr("framework.database.connection.set_current_tenant", lambda *_args: None)
    monkeypatch.setattr("framework.database.connection.get_database", AsyncMock(return_value=fake_db))
    monkeypatch.setattr(
        "framework.services.service_registry.ServiceRegistry.get",
        lambda *_args, **_kwargs: SimpleNamespace(create_chat_completion=_create_chat_completion),
    )

    sleep_time.schedule_memory_creation(conversation_id, "user-1", tenant_id)
    await scheduled.pop()

    # Both paid calls happened (so the ordering claim is not vacuous), and the
    # digest freeze precedes every one of them. No abandonment ran, so nothing
    # short-circuited the run before it reached a provider.
    assert events == ["prepare_maintenance", "embed_memory_query", "create_chat_completion"]
    # The chat boundary must also be handed a way to arm the flag: the Wiki
    # operation reaches a provider without embedding first.
    assert chat_dispatch_hooks and all(callable(hook) for hook in chat_dispatch_hooks)


@pytest.mark.parametrize(
    ("fail_before_any_paid_call", "expected_abandonment"),
    [(True, ["abandon:preparation_error"]), (False, [])],
)
async def test_only_a_failure_before_the_first_paid_call_hands_its_claim_back(
    monkeypatch, fail_before_any_paid_call: bool, expected_abandonment: list[str]
):
    """The dispatch flag must track the first paid call, not the digest freeze.

    Both cases fail after ``prepare_maintenance`` has frozen a digest, so the
    digest cannot be what decides them. The only difference is whether a paid
    embedding ran first, and that must be the whole difference in disposition:

    * failing before it releases the exact token, which is the base behaviour
      ``release_undispatched`` no longer needs to cover;
    * failing after it retains the claim, because the tenant was charged and
      only settled evidence may retire that interval.

    Dropping ``on_provider_dispatch`` anywhere between ``schedule_memory_creation``
    and a provider boundary collapses the second case into the first, releasing
    a claim whose call was already billed. This is the test that notices.
    """
    events: list[str] = []
    scheduled: list = []

    async def _prepare(claim, *, reviewed_parts):  # noqa: ARG001
        events.append("prepare_maintenance")
        return claim

    async def _embed_memory_query(query, *, model, on_provider_dispatch=None):  # noqa: ARG001
        if on_provider_dispatch is not None:
            on_provider_dispatch()
        events.append("embed_memory_query")
        return [0.0] * 8

    async def _list_core_memories(*_args, **_kwargs):
        # Runs before the embedding on the user-only path, so raising here is a
        # failure with a frozen digest and no paid call behind it.
        if fail_before_any_paid_call:
            raise RuntimeError("preparation failed before any provider dispatch")
        return []

    async def _create_chat_completion(**_kwargs):
        raise RuntimeError("provider failed after the embedding was already charged")

    async def _claim(conversation, user, operation, *, allow_fresh_owner_activity=False):
        assert isinstance(allow_fresh_owner_activity, bool)
        if operation != "memory":
            return None
        return MaintenanceClaim(
            conversation_id=conversation,
            operation=operation,
            token=uuid4(),
            structural_version=0,
            after_seq=-1,
            through_seq=999999,
            user_id=user,
            review_digest=None,
        )

    async def _finish(claim, *, completed_seq, outcome):  # noqa: ARG001
        events.append(f"finish:{outcome}")
        return True

    async def _abandon(claim, *, outcome):  # noqa: ARG001
        events.append(f"abandon:{outcome}")
        return True

    parts = [
        ConversationPartData(
            id=f"review_part_{seq}",
            conversation_id="conv-dispatch-flag",
            part_type="user" if seq % 2 == 0 else "agent_text",
            content=f"msg {seq}",
            seq=seq,
        )
        for seq in range(4)
    ]
    fake_db = SimpleNamespace(get_conversation_parts=AsyncMock(return_value=parts))

    monkeypatch.setattr(sleep_time.settings, "AGENTFLOW_SLEEP_TIME_ENABLED", True)
    monkeypatch.setattr(sleep_time, "_schedule_counter", {})
    monkeypatch.setattr(sleep_time, "fire_and_forget", lambda coro, **_kwargs: scheduled.append(coro))
    monkeypatch.setattr(sleep_time.asyncio, "sleep", AsyncMock(return_value=None))
    monkeypatch.setattr(sleep_time, "_get_redis", AsyncMock(return_value=None))
    monkeypatch.setattr(sleep_time, "_memory_enabled", AsyncMock(return_value=True))
    monkeypatch.setattr(sleep_time, "get_tenant_id", lambda: "tenant-dispatch-flag")
    monkeypatch.setattr(sleep_time, "validate_memory_embedding_pricing", AsyncMock(return_value=None))
    monkeypatch.setattr(sleep_time, "claim_maintenance", _claim)
    monkeypatch.setattr(sleep_time, "prepare_maintenance", _prepare)
    monkeypatch.setattr(sleep_time, "finish_maintenance", _finish)
    monkeypatch.setattr(sleep_time, "abandon_maintenance_safely", _abandon)
    monkeypatch.setattr(sleep_time, "has_claimable_maintenance", AsyncMock(return_value=False))
    monkeypatch.setattr("framework.memory.embedding.embed_memory_query", _embed_memory_query)
    monkeypatch.setattr("framework.memory.memory_service.list_core_memories", _list_core_memories)
    monkeypatch.setattr("framework.memory.memory_service.select_archival_candidates", AsyncMock(return_value=[]))
    monkeypatch.setattr("framework.context.tool_context.set_full_context", lambda **_kwargs: None)
    monkeypatch.setattr("framework.context.tool_context.build_internal_proxy_principal", lambda **_kwargs: object())
    monkeypatch.setattr("framework.database.connection.set_current_tenant", lambda *_args: None)
    monkeypatch.setattr("framework.database.connection.get_database", AsyncMock(return_value=fake_db))
    monkeypatch.setattr(
        "framework.services.service_registry.ServiceRegistry.get",
        lambda *_args, **_kwargs: SimpleNamespace(create_chat_completion=_create_chat_completion),
    )

    sleep_time.schedule_memory_creation("conv-dispatch-flag", "user-1", "tenant-dispatch-flag")
    await scheduled.pop()

    assert [event for event in events if event.startswith(("abandon:", "finish:"))] == expected_abandonment
    # Both runs froze a digest first, so the digest is provably not what decided
    # the disposition; the paid embedding is.
    assert events[0] == "prepare_maintenance"
    assert ("embed_memory_query" in events) is not fail_before_any_paid_call
