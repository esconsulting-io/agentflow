"""Optional per-run spend cap: a third admission counter beside the user and funder caps.

A run (for example an evaluation run) may carry a cap. Every provider call made
under it, by any agent turn, is reserved against one tenant-wide run projection
before dispatch, with the same hold, settle and release semantics as the user
counter. The projection is rebuilt from the same attempt bindings and delivery
events as the user and funder counters; there is no run spend ledger.

The projection is tenant-wide, not per month, so a run that crosses a month
boundary keeps one counter.
"""

from dataclasses import dataclass
from decimal import Decimal
import hashlib
import json

from pydantic import BaseModel, ConfigDict, Field, field_validator

from framework.budget.funder_authority import ReservationDenied, usd_units
from framework.budget.identity import TenantShardIdentity
from framework.budget.user_redis import MemberRedisCounter
from framework.utils.validation import is_unpadded_str


class RunReservationDenied(ReservationDenied):
    """The run's own cap denied the reservation; the user and funder caps were not the reason."""


class RunBudget(BaseModel):
    """The cap a run's provider calls are admitted against, captured on each attempt."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    run_id: str = Field(min_length=1, strict=True)
    cap_usd: Decimal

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
