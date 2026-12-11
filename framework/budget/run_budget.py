"""Optional per-run spend cap: a third admission counter beside the user and funder caps.

A run (for example an evaluation run) may carry a cap. Every provider call made
under it, by any agent turn, is registered on one tenant-wide run projection
before dispatch and adds its settled charge there. An enforced call is refused
once the run's settled spend has reached the cap; a call that is not enforced,
such as an evaluation judge's, is only counted. Nothing is held for calls in
flight, so they can take the run's spend past the cap.

The projection is rebuilt from the same attempt bindings and delivery events as
the user and funder counters; there is no run spend ledger. It is tenant-wide,
not per month, so a run that crosses a month boundary keeps one counter.
"""

from dataclasses import dataclass
from decimal import Decimal
import hashlib
import json
import uuid

from pydantic import BaseModel, ConfigDict, Field, field_validator

from framework.budget.funder_authority import ReservationDenied, usd_units
from framework.budget.identity import TenantShardIdentity
from framework.budget.user_redis import MemberRedisCounter
from framework.utils.validation import is_unpadded_str


class RunReservationDenied(ReservationDenied):
    """The run's settled spend has reached its cap; the user and funder caps were not the reason."""


class RunBudget(BaseModel):
    """The cap a run's provider calls are admitted against, captured on each attempt."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    run_id: str = Field(min_length=1, strict=True)
    cap_usd: Decimal
    enforced: bool = Field(default=True, description="Whether reaching the cap refuses the call or only counts it.")

    @field_validator("run_id")
    @classmethod
    def exact_run_id(cls, value: str) -> str:
        if not is_unpadded_str(value):
            raise ValueError("run_id must be unpadded")
        return value

    @field_validator("cap_usd")
    @classmethod
    def exact_positive_cap(cls, value: Decimal) -> Decimal:
        if usd_units(value) == 0:
            raise ValueError("A run cap must be a positive USD amount")
        return value


@dataclass(frozen=True)
class RunCounter:
    shard: TenantShardIdentity
    run_id: str

    @property
    def prefix(self) -> str:
        identity = json.dumps([self.shard.environment, self.shard.tenant_shard_key])
        return "agentflow:runs:v1:{" + hashlib.sha256(identity.encode()).hexdigest() + "}"

    @property
    def member_key(self) -> str:
        if not self.run_id:
            raise ValueError("Run counter requires a run identity")
        return hashlib.sha256(self.run_id.encode()).hexdigest()


class RunRedisCounter(MemberRedisCounter):
    label = "run"
    denied = RunReservationDenied

    async def admit(self, counter: RunCounter, attempt_id: uuid.UUID, digest: str, budget: RunBudget) -> str:
        """Register a call whose outcome will add its charge, or deny an enforced one at the cap."""
        return await self.reserve(counter, attempt_id, digest, Decimal(0), budget.cap_usd, enforce=budget.enforced)
