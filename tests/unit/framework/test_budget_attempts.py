import asyncio
from contextlib import asynccontextmanager
from datetime import date
from decimal import Decimal
from typing import AsyncIterator
import uuid

import pytest

from framework.billing.pricing import compute_cost
from framework.budget import attempts
from framework.budget.attempts import (
    AdmittedBudgetAttempt,
    ProviderAttemptBudgetManager,
    admitted_budget_attempt_from_snapshot,
    admitted_budget_attempt_snapshot,
    maximum_provider_attempt_cost_usd,
    maximum_unit_priced_attempt_cost_usd,
)
from framework.budget.context import BudgetContext, BudgetSubject
from framework.budget.enforcement import BudgetAdmissionUnavailable, BudgetCounterFence, BudgetOperationPlan
from framework.budget.escrow import BudgetRedisNamespace, prepare_redis_counter_set
from framework.budget.identity import (
    BudgetCounterSpec,
    BudgetPeriod,
    TenantShardIdentity,
    canonical_budget_subject_key,
    canonical_dimension_set_key,
)
from framework.budget.policy import BudgetPolicyDocument
from framework.budget.policy_store import ActiveBudgetPolicy, BudgetPolicyNotProvisionedError
from framework.budget.resolution import BudgetAttemptDimensions
from framework.llm.model_registry import canonical_rate_string, get_model_spec


@pytest.mark.parametrize(
    ("model_name", "expected"),
    [
        # gpt-5.4-mini publishes no cache-write rate ($0.75/1M in, $4.50/1M out).
        # Billing prices an unpublished cache write at 2x input, so the bound is
        # the cache-write shape (1000 * 0.0015 + 500 * 0.0045 per 1k), not the
        # plain input shape it would under-reserve at.
        ("openai/gpt-5.4-mini", Decimal("0.00375000")),
        ("anthropic/claude-sonnet-4-6", Decimal("0.01350000")),
    ],
)
def test_maximum_attempt_cost_uses_exact_published_upper_bound(model_name: str, expected: Decimal) -> None:
    amount = maximum_provider_attempt_cost_usd(model_name=model_name, input_tokens=1000, max_output_tokens=500)

    assert isinstance(amount, Decimal)
    assert amount == expected
    assert amount.as_tuple().exponent == -8


def test_maximum_attempt_cost_covers_worst_case_billing_for_unpublished_cache_writes() -> None:
    """Admission must reserve at least what billing can actually charge.

    A route with no published cache-write rate still bills cache-write tokens at
    2x input, so the bound has to include that scenario or the attempt spends
    past its reservation.
    """
    billed = compute_cost(
        model_name="openai/gpt-5.4-mini",
        input_tokens=0,
        output_tokens=500,
        cache_write_tokens=1000,
        cache_write_ttl="1h",
    )
    bound = maximum_provider_attempt_cost_usd(
        model_name="openai/gpt-5.4-mini",
        input_tokens=1000,
        max_output_tokens=500,
    )

    # The 2x-input substitute really applied: the route publishes no cache-write
    # rate, so this is the conservative ceiling, not a published price.
    input_rate = get_model_spec("openai/gpt-5.4-mini").cost_per_1k_tokens["input"]
    assert billed["pricing_basis"]["cache_write_rate_per_1k"] == canonical_rate_string(2 * input_rate)
    assert bound >= Decimal(str(billed["total_cost_usd"]))


def test_unbounded_provider_attempt_fails_closed() -> None:
    with pytest.raises(BudgetAdmissionUnavailable, match="finite max_output_tokens"):
        maximum_provider_attempt_cost_usd(
            model_name="openai/gpt-5.4-mini",
            input_tokens=1000,
            max_output_tokens=None,
        )


def test_unit_priced_attempt_cost_is_exact_and_conservative() -> None:
    amount = maximum_unit_priced_attempt_cost_usd(
        billable_units_upper_bound=1234,
        cost_per_unit_usd="0.00000013",
    )

    assert amount == Decimal("0.00016042")
    assert amount.as_tuple().exponent == -8


@pytest.mark.parametrize("units,rate", [(0, "0.01"), (1, "0"), (1, "Infinity")])
def test_unit_priced_attempt_requires_positive_finite_bound(units: int, rate: str) -> None:
    with pytest.raises(BudgetAdmissionUnavailable):
        maximum_unit_priced_attempt_cost_usd(
            billable_units_upper_bound=units,
            cost_per_unit_usd=rate,
        )


@pytest.mark.asyncio
async def test_provider_path_provisions_registered_policy_once_on_first_use(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Session:
        commits = 0

        async def commit(self) -> None:
            self.commits += 1

    session = Session()

    @asynccontextmanager
    async def session_factory() -> AsyncIterator[Session]:
        yield session

    policy = ActiveBudgetPolicy(
        policy_id="extension-account",
        version=1,
        lock_version=1,
        digest="d" * 64,
        document=BudgetPolicyDocument(monthly_cap_usd="250", user_budget_enabled=False),
    )
    reads = 0
    provisions = 0

    async def get_active(_session: object, *, policy_id: str) -> ActiveBudgetPolicy:
        nonlocal reads
        reads += 1
        assert policy_id == "extension-account"
        raise BudgetPolicyNotProvisionedError(policy_id)

    async def ensure_policy(
        _session: object,
        *,
        policy_id: str,
        default_document: BudgetPolicyDocument,
    ) -> ActiveBudgetPolicy:
        nonlocal provisions
        provisions += 1
        assert policy_id == "extension-account"
        assert default_document == policy.document
        return policy

    monkeypatch.setattr(attempts, "get_active_budget_policy_in_session", get_active)
    monkeypatch.setattr(attempts, "ensure_budget_policy_in_session", ensure_policy)
    monkeypatch.setattr(attempts, "registered_budget_policy_default", lambda _policy_id: policy.document)

    manager = object.__new__(ProviderAttemptBudgetManager)
    manager._session_factory = session_factory
    manager._policy_cache = {}
    manager._policy_cache_lock = asyncio.Lock()

    first = await manager._active_policy("extension-account")
    second = await manager._active_policy("extension-account")

    assert first is second is policy
    assert reads == 1
    assert provisions == 1
    assert session.commits == 1


def test_admitted_attempt_snapshot_round_trips_restart_state() -> None:
    context = BudgetContext(
        provider="default",
        primarySubject=BudgetSubject(provider="default", subjectType="tenant", subjectId="tenant-a"),
        enabledGuardrailKinds=(),
    )
    subject_key = canonical_budget_subject_key(context)
    dimension_set_key = canonical_dimension_set_key({})
    shard = TenantShardIdentity.from_tenant_database(environment="test", tenant_database="tenant-a")
    fence = BudgetCounterFence(
        spec=BudgetCounterSpec(
            subject_key=subject_key,
            counter_kind="primary",
            dimension_set_key=dimension_set_key,
            monthly_cap_usd=Decimal("100.00000000"),
            reservation_usd=Decimal("1.25000000"),
        ),
        counter_generation=2,
        policy_fingerprint="a" * 64,
        grant_sequence_watermark=7,
    )
    _ordered, reservation_digest = prepare_redis_counter_set((fence.redis_reservation(),))
    period = BudgetPeriod(period_start=date(2026, 8, 1), next_period_start=date(2026, 9, 1))
    plan = BudgetOperationPlan(
        operation_id=uuid.uuid4(),
        event_key="provider_batch_job-1_0",
        period=period,
        tenant_shard_key=shard.tenant_shard_key,
        subject_key=subject_key,
        attribution_subject_key=subject_key,
        redis_epoch=3,
        reservation_token=uuid.uuid4(),
        reservation_digest=reservation_digest,
        counters=(fence,),
    )
    attempt = AdmittedBudgetAttempt(
        plan=plan,
        namespace=BudgetRedisNamespace(
            shard=shard,
            period_start=period.period_start,
            primary_subject_key=subject_key,
            redis_epoch=3,
        ),
        policy_lock_version=4,
        policy_id="default",
        policy_version=5,
        policy_digest="c" * 64,
        budget_context=context,
        dimensions=BudgetAttemptDimensions(
            requested_model="openai/gpt-5.4-mini",
            resolved_model="openai/gpt-5.4-mini",
            provider="openai",
            operation="provider_batch",
            service_tier="batch",
        ),
    )

    restored = admitted_budget_attempt_from_snapshot(admitted_budget_attempt_snapshot(attempt))

    assert restored == attempt


@pytest.mark.asyncio
async def test_provider_path_reserves_before_committing_provider_ready_journal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []
    manager = object.__new__(ProviderAttemptBudgetManager)
    attempt = AdmittedBudgetAttempt(
        plan=object(),  # type: ignore[arg-type]
        namespace=object(),  # type: ignore[arg-type]
        policy_lock_version=1,
        policy_id="default",
        policy_version=1,
        policy_digest="d" * 64,
        budget_context=object(),  # type: ignore[arg-type]
        dimensions=object(),  # type: ignore[arg-type]
    )

    async def prepare(_manager: ProviderAttemptBudgetManager, **_kwargs: object) -> AdmittedBudgetAttempt:
        calls.append("redis-reserved")
        return attempt

    async def mark_started(
        _manager: ProviderAttemptBudgetManager,
        admitted: AdmittedBudgetAttempt,
    ) -> None:
        assert admitted is attempt
        assert calls == ["redis-reserved"]
        calls.append("provider-boundary")

    monkeypatch.setattr(ProviderAttemptBudgetManager, "prepare", prepare)
    monkeypatch.setattr(ProviderAttemptBudgetManager, "mark_provider_started", mark_started)

    result = await manager.prepare_for_provider(
        event_key="attempt-1",
        budget_context=object(),  # type: ignore[arg-type]
        reservation_usd=Decimal("1"),
        attempt_dimensions=object(),  # type: ignore[arg-type]
        pricing_version="test-v1",
    )

    assert calls == ["redis-reserved", "provider-boundary"]
    assert result.provider_started is True


@pytest.mark.asyncio
async def test_provider_path_returns_redis_escrow_when_journal_commit_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager = object.__new__(ProviderAttemptBudgetManager)
    attempt = AdmittedBudgetAttempt(
        plan=object(),  # type: ignore[arg-type]
        namespace=object(),  # type: ignore[arg-type]
        policy_lock_version=1,
        policy_id="default",
        policy_version=1,
        policy_digest="d" * 64,
        budget_context=object(),  # type: ignore[arg-type]
        dimensions=object(),  # type: ignore[arg-type]
    )
    aborts: list[AdmittedBudgetAttempt] = []

    async def prepare(_manager: ProviderAttemptBudgetManager, **_kwargs: object) -> AdmittedBudgetAttempt:
        return attempt

    async def fail_journal(
        _manager: ProviderAttemptBudgetManager,
        _attempt: AdmittedBudgetAttempt,
    ) -> None:
        raise RuntimeError("postgres unavailable")

    async def abort(
        _manager: ProviderAttemptBudgetManager,
        admitted: AdmittedBudgetAttempt,
    ) -> None:
        aborts.append(admitted)

    monkeypatch.setattr(ProviderAttemptBudgetManager, "prepare", prepare)
    monkeypatch.setattr(ProviderAttemptBudgetManager, "mark_provider_started", fail_journal)
    monkeypatch.setattr(ProviderAttemptBudgetManager, "abort_before_provider", abort)

    with pytest.raises(RuntimeError, match="postgres unavailable"):
        await manager.prepare_for_provider(
            event_key="attempt-1",
            budget_context=object(),  # type: ignore[arg-type]
            reservation_usd=Decimal("1"),
            attempt_dimensions=object(),  # type: ignore[arg-type]
            pricing_version="test-v1",
        )

    assert aborts == [attempt]


@pytest.mark.asyncio
async def test_provider_path_replans_once_when_durable_fences_rotate_before_dispatch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager = object.__new__(ProviderAttemptBudgetManager)
    first_attempt = AdmittedBudgetAttempt(
        plan=object(),  # type: ignore[arg-type]
        namespace=object(),  # type: ignore[arg-type]
        policy_lock_version=1,
        policy_id="default",
        policy_version=1,
        policy_digest="d" * 64,
        budget_context=object(),  # type: ignore[arg-type]
        dimensions=object(),  # type: ignore[arg-type]
    )
    refreshed_attempt = AdmittedBudgetAttempt(
        plan=object(),  # type: ignore[arg-type]
        namespace=object(),  # type: ignore[arg-type]
        policy_lock_version=2,
        policy_id="default",
        policy_version=2,
        policy_digest="e" * 64,
        budget_context=object(),  # type: ignore[arg-type]
        dimensions=object(),  # type: ignore[arg-type]
    )
    prepared = [first_attempt, refreshed_attempt]
    prepare_kwargs: list[dict[str, object]] = []
    starts: list[object] = []
    aborted: list[object] = []
    budget_context = type("BudgetContextStub", (), {"policy_template_id": "default"})()
    manager._authority_cache = {("stale",): object()}
    manager._policy_cache = {"default": object()}

    async def prepare(
        _manager: ProviderAttemptBudgetManager,
        **_kwargs: object,
    ) -> AdmittedBudgetAttempt:
        prepare_kwargs.append(_kwargs)
        return prepared.pop(0)

    async def mark_started(
        _manager: ProviderAttemptBudgetManager,
        attempt: AdmittedBudgetAttempt,
    ) -> None:
        starts.append(attempt)
        if attempt is first_attempt:
            raise attempts.BudgetCounterFenceChanged("Budget counter fences changed before provider dispatch")

    async def abort(
        _manager: ProviderAttemptBudgetManager,
        attempt: AdmittedBudgetAttempt,
    ) -> None:
        aborted.append(attempt)

    monkeypatch.setattr(ProviderAttemptBudgetManager, "prepare", prepare)
    monkeypatch.setattr(ProviderAttemptBudgetManager, "mark_provider_started", mark_started)
    monkeypatch.setattr(ProviderAttemptBudgetManager, "abort_before_provider", abort)

    result = await manager.prepare_for_provider(
        event_key="attempt-1",
        budget_context=budget_context,  # type: ignore[arg-type]
        reservation_usd=Decimal("1"),
        attempt_dimensions=object(),  # type: ignore[arg-type]
        pricing_version="test-v1",
    )

    assert result.plan is refreshed_attempt.plan
    assert result.provider_started is True
    assert starts == [first_attempt, refreshed_attempt]
    assert aborted == [first_attempt]
    assert prepare_kwargs[0]["_operation_id"] is None
    assert isinstance(prepare_kwargs[1]["_operation_id"], uuid.UUID)
    assert manager._authority_cache == {}
    assert manager._policy_cache == {}


@pytest.mark.asyncio
async def test_pooled_account_registers_reference_data_without_a_new_grant() -> None:
    """An account drawing on its HQ pool must still register its own reference data.

    Enforcement stays on the pool while reporting moves to the account, so no
    new capacity is granted. Registering subjects and lineage at grant time
    therefore loses them, which produced a foreign-key violation on the
    operation write and silently dropped the account from every rollup.
    """

    from framework.budget.context import BudgetLineageRef
    from framework.budget.enforcement import (
        _ensure_operation_reference_data,
        _lineage_for,
        _subject_rows_for,
        reset_reference_data_cache,
    )

    pool = BudgetSubject(provider="fabrikam", subjectType="hq_pool", subjectId="hq-1")
    account = BudgetSubject(provider="fabrikam", subjectType="account", subjectId="loc-a")
    context = BudgetContext(
        provider="fabrikam",
        primarySubject=pool,
        attributionSubject=account,
        reportingLineage=(
            BudgetLineageRef(provider="fabrikam", subjectType="product", subjectId="prod-1"),
            BudgetLineageRef(provider="fabrikam", subjectType="account", subjectId="hq-1"),
            BudgetLineageRef(provider="fabrikam", subjectType="account", subjectId="loc-a"),
        ),
        enabledGuardrailKinds=(),
    )

    statements: list[str] = []

    class _RecordingSession:
        async def execute(self, statement: object, params: object = None) -> None:
            statements.append(str(statement))

    plan = BudgetOperationPlan(
        operation_id=uuid.uuid4(),
        event_key="pooled-account-1",
        period=BudgetPeriod(period_start=date(2026, 8, 1), next_period_start=date(2026, 9, 1)),
        tenant_shard_key="shard",
        subject_key=canonical_budget_subject_key(context),
        attribution_subject_key="attribution",
        redis_epoch=1,
        reservation_token=uuid.uuid4(),
        reservation_digest="b" * 64,
        counters=(),
        subject_rows=_subject_rows_for(context),
        lineage_key=_lineage_for(context)[0],
        lineage_members=_lineage_for(context)[1],
    )

    # The plan carries both subjects, so the operation's foreign keys resolve.
    assert len(plan.subject_rows) == 2
    assert {row[3] for row in plan.subject_rows} == {"hq-1", "loc-a"}
    # And the full lineage, so the account is not dropped from descendant rollups.
    assert [member[3] for member in plan.lineage_members] == ["prod-1", "hq-1", "loc-a"]

    reset_reference_data_cache()
    await _ensure_operation_reference_data(_RecordingSession(), (plan,))

    written = " ".join(statements)
    assert "INSERT INTO budget_subjects" in written
    assert "INSERT INTO budget_reporting_lineages" in written
    assert "INSERT INTO budget_reporting_lineage_members" in written


@pytest.mark.asyncio
async def test_reference_data_inserts_are_ordered_for_concurrent_admissions() -> None:
    """Overlapping subjects must be locked in the same order by every caller.

    Concurrent admissions in one tenant share subjects - the HQ pool above two
    accounts - while their batches are composed differently. Inserting in batch
    order would let two transactions take the speculative-insert locks in
    opposite orders and deadlock, so every statement is ordered by key.
    """

    import json as _json

    from framework.budget.enforcement import (
        _ensure_subject_rows,
        reset_reference_data_cache,
    )

    rows_a = (
        ("key-c", "fabrikam", "account", "loc-b"),
        ("key-a", "fabrikam", "hq_pool", "hq-1"),
        ("key-b", "fabrikam", "account", "loc-a"),
    )
    rows_b = (
        ("key-b", "fabrikam", "account", "loc-a"),
        ("key-c", "fabrikam", "account", "loc-b"),
        ("key-a", "fabrikam", "hq_pool", "hq-1"),
    )

    async def capture(rows: tuple[tuple[str, str, str, str], ...]) -> list[str]:
        # Each capture models a distinct worker, which has registered nothing yet.
        reset_reference_data_cache()
        captured: list[str] = []

        class _Session:
            async def execute(self, _statement: object, params: object = None) -> None:
                if isinstance(params, dict) and "rows" in params:
                    captured.extend(item["subject_key"] for item in _json.loads(params["rows"]))

        await _ensure_subject_rows(_Session(), *rows)
        return captured

    order_a = await capture(rows_a)
    order_b = await capture(rows_b)
    assert order_a == order_b == ["key-a", "key-b", "key-c"]


def test_refill_never_lends_a_small_cap_out_in_one_block() -> None:
    """A refill is bounded by the cap it draws on, not just by reservation size.

    Grants are capacity lent to Redis so admission avoids a PostgreSQL round
    trip, and lent capacity counts as authorized because Redis may hand it out
    at any moment. Sizing a refill purely as a multiple of one reservation asks
    for more than a small cap holds; PostgreSQL clamps that to the remaining
    headroom, and the pool then reads as fully used with almost nothing spent.
    """

    from framework.budget.attempts import _refill_request_usd

    # A large-context turn against a one-dollar cap: batching 32 of them would
    # claim the entire budget in a single grant.
    assert _refill_request_usd(
        reservation_usd=Decimal("0.13"),
        monthly_cap_usd=Decimal("1.00"),
        refill_multiple=32,
    ) == Decimal("0.25000000")


def test_refill_still_batches_when_the_cap_is_large() -> None:
    """Batching is what keeps admission off the authority on the hot path."""

    from framework.budget.attempts import _refill_request_usd

    assert _refill_request_usd(
        reservation_usd=Decimal("0.13"),
        monthly_cap_usd=Decimal("100.00"),
        refill_multiple=32,
    ) == Decimal("4.16000000")


def test_refill_always_funds_at_least_one_reservation() -> None:
    """A cap that still admits a call must be able to fund it.

    Capping the share alone would starve a counter whose single reservation is
    a large fraction of its cap, refusing a call the cap actually allows.
    """

    from framework.budget.attempts import _refill_request_usd

    assert _refill_request_usd(
        reservation_usd=Decimal("0.40"),
        monthly_cap_usd=Decimal("1.00"),
        refill_multiple=32,
    ) == Decimal("0.40000000")
