"""Pure conservation accounting for PostgreSQL capacity grants."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
import hashlib
import json
import uuid

from framework.budget.identity import TenantShardIdentity, require_sha256_digest
from framework.budget.policy import exact_usd

_ZERO = Decimal("0.00000000")


class BudgetGrantInvariantError(RuntimeError):
    """Durable grant accounting cannot be advanced without violating conservation."""


def exact_actual_usd(value: Decimal | int) -> Decimal:
    """Validate a provider actual without applying the enforcement quantum."""

    amount = value if isinstance(value, Decimal) else Decimal(str(value))
    if not amount.is_finite() or amount < 0:
        raise ValueError("Actual provider cost must be finite and non-negative")
    return amount


@dataclass(frozen=True, slots=True)
class BudgetCounterFunding:
    """Authoritative balance state locked only on the bounded refill path."""

    shard: TenantShardIdentity
    period_start: date
    counter_key: str
    counter_generation: int
    policy_fingerprint: str
    redis_epoch: int
    next_grant_sequence: int
    settlement_watermark: int
    monthly_cap_usd: Decimal
    committed_actual_usd: Decimal
    unsettled_reserved_usd: Decimal
    outstanding_granted_usd: Decimal
    retained_recovery_usd: Decimal

    def __post_init__(self) -> None:
        if self.period_start.day != 1:
            raise ValueError("period_start must be the first UTC calendar day of a month")
        require_sha256_digest(self.counter_key, field_name="counter_key")
        require_sha256_digest(self.policy_fingerprint, field_name="policy_fingerprint")
        for field_name in ("counter_generation", "redis_epoch", "next_grant_sequence"):
            if getattr(self, field_name) <= 0:
                raise ValueError(f"{field_name} must be positive")
        if self.settlement_watermark < 0:
            raise ValueError("settlement_watermark must be non-negative")
        object.__setattr__(self, "committed_actual_usd", exact_actual_usd(self.committed_actual_usd))
        for field_name in (
            "monthly_cap_usd",
            "unsettled_reserved_usd",
            "outstanding_granted_usd",
            "retained_recovery_usd",
        ):
            object.__setattr__(self, field_name, exact_usd(getattr(self, field_name)))

    @property
    def accounted_usd(self) -> Decimal:
        return exact_usd(
            self.committed_actual_usd
            + self.unsettled_reserved_usd
            + self.outstanding_granted_usd
            + self.retained_recovery_usd
        )

    @property
    def grantable_usd(self) -> Decimal:
        return exact_usd(max(self.monthly_cap_usd - self.accounted_usd, _ZERO))

    @property
    def over_limit(self) -> bool:
        return self.accounted_usd > self.monthly_cap_usd


@dataclass(frozen=True, slots=True)
class BudgetCounterEventFold:
    """One immutable reservation transition ordered by settlement sequence."""

    settlement_sequence: int
    redis_epoch: int
    counter_generation: int
    event_kind: str
    reserved_cost_usd: Decimal
    actual_cost_usd: Decimal | None = None
    redis_capacity_returned: bool = False

    def __post_init__(self) -> None:
        if self.settlement_sequence <= 0:
            raise ValueError("settlement_sequence must be positive")
        if self.redis_epoch <= 0 or self.counter_generation <= 0:
            raise ValueError("event fences must be positive")
        if self.event_kind not in {"reserved", "settled", "released", "recovery_required"}:
            raise ValueError("Unsupported budget counter event kind")
        object.__setattr__(self, "reserved_cost_usd", exact_usd(self.reserved_cost_usd))
        if self.actual_cost_usd is not None:
            object.__setattr__(self, "actual_cost_usd", exact_actual_usd(self.actual_cost_usd))
        if self.event_kind == "settled" and self.actual_cost_usd is None:
            raise ValueError("settled events require actual_cost_usd")


@dataclass(frozen=True, slots=True)
class FoldedBudgetCounter:
    funding: BudgetCounterFunding
    settled_request_count: int


def fold_counter_events(
    funding: BudgetCounterFunding,
    events: tuple[BudgetCounterEventFold, ...],
) -> FoldedBudgetCounter:
    """Fold new immutable events without scanning prior settlement history."""

    committed = funding.committed_actual_usd
    unsettled = funding.unsettled_reserved_usd
    outstanding = funding.outstanding_granted_usd
    retained = funding.retained_recovery_usd
    watermark = funding.settlement_watermark
    settled_requests = 0
    for event in events:
        if event.settlement_sequence <= watermark:
            raise BudgetGrantInvariantError("Counter events must follow the durable settlement watermark")
        same_fence = event.redis_epoch == funding.redis_epoch and event.counter_generation == funding.counter_generation
        reserved = event.reserved_cost_usd
        if event.event_kind == "reserved":
            if same_fence:
                outstanding -= reserved
            else:
                retained -= reserved
            unsettled += reserved
        elif event.event_kind == "settled":
            unsettled -= reserved
            actual = event.actual_cost_usd or _ZERO
            committed += actual
            unused = max(reserved - exact_usd(actual), _ZERO)
            if same_fence and event.redis_capacity_returned:
                outstanding += unused
            else:
                retained += unused
            settled_requests += 1
        elif event.event_kind == "released":
            unsettled -= reserved
            if same_fence and event.redis_capacity_returned:
                outstanding += reserved
            else:
                retained += reserved
        watermark = event.settlement_sequence
        if min(committed, unsettled, outstanding, retained) < _ZERO:
            raise BudgetGrantInvariantError("Counter events exceed previously authorized capacity")
    next_funding = BudgetCounterFunding(
        shard=funding.shard,
        period_start=funding.period_start,
        counter_key=funding.counter_key,
        counter_generation=funding.counter_generation,
        policy_fingerprint=funding.policy_fingerprint,
        redis_epoch=funding.redis_epoch,
        next_grant_sequence=funding.next_grant_sequence,
        settlement_watermark=watermark,
        monthly_cap_usd=funding.monthly_cap_usd,
        committed_actual_usd=committed,
        unsettled_reserved_usd=unsettled,
        outstanding_granted_usd=outstanding,
        retained_recovery_usd=retained,
    )
    return FoldedBudgetCounter(funding=next_funding, settled_request_count=settled_requests)


@dataclass(frozen=True, slots=True)
class CapacityGrantIntent:
    refill_id: uuid.UUID
    period_start: date
    counter_key: str
    counter_generation: int
    policy_fingerprint: str
    redis_epoch: int
    grant_sequence: int
    settlement_watermark: int
    capacity_usd: Decimal
    proof_digest: str
    expires_at: datetime


def issue_capacity_grant(
    funding: BudgetCounterFunding,
    *,
    refill_id: uuid.UUID,
    requested_usd: Decimal,
    expires_at: datetime,
) -> CapacityGrantIntent:
    """Create the deterministic intent persisted with a bounded grant."""

    requested = exact_usd(requested_usd)
    if requested <= 0:
        raise ValueError("requested_usd must be positive")
    if expires_at.tzinfo is None or expires_at.utcoffset() is None:
        raise ValueError("expires_at must be timezone-aware")
    capacity = min(requested, funding.grantable_usd)
    proof_payload = [
        funding.shard.environment,
        funding.shard.tenant_shard_key,
        funding.period_start.isoformat(),
        funding.counter_key,
        funding.counter_generation,
        funding.policy_fingerprint,
        funding.redis_epoch,
        str(refill_id),
        funding.next_grant_sequence,
        funding.settlement_watermark,
        format(capacity, "f"),
        expires_at.isoformat(),
    ]
    proof_digest = hashlib.sha256(json.dumps(proof_payload, separators=(",", ":")).encode()).hexdigest()
    return CapacityGrantIntent(
        refill_id=refill_id,
        period_start=funding.period_start,
        counter_key=funding.counter_key,
        counter_generation=funding.counter_generation,
        policy_fingerprint=funding.policy_fingerprint,
        redis_epoch=funding.redis_epoch,
        grant_sequence=funding.next_grant_sequence,
        settlement_watermark=funding.settlement_watermark,
        capacity_usd=capacity,
        proof_digest=proof_digest,
        expires_at=expires_at,
    )


__all__ = [
    "BudgetCounterEventFold",
    "BudgetCounterFunding",
    "BudgetGrantInvariantError",
    "CapacityGrantIntent",
    "FoldedBudgetCounter",
    "fold_counter_events",
    "exact_actual_usd",
    "issue_capacity_grant",
]
