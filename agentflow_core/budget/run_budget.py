"""Optional per-run spend cap: a third admission counter beside the user and funder caps.

A run (for example an evaluation run) may carry a cap. Every provider call made
under it, by any agent turn, is registered on one tenant-wide run projection
before dispatch. The run reserves the same worst-case price as monthly
admission and replaces it with the charge at settlement.

The projection is rebuilt from the same attempt bindings and delivery events as
the user and funder counters; there is no run spend ledger. It is tenant-wide,
not per month, so a run that crosses a month boundary keeps one counter.
"""

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
import hashlib
import json

from agentflow_core.budget.funder_authority import ReservationDenied
from agentflow_core.budget.identity import TenantShardIdentity
from agentflow_core.budget.user_redis import MemberRedisCounter

active_run_id: ContextVar[str | None] = ContextVar("budget_run_id", default=None)


@contextmanager
def run_admission_scope(run_id: str) -> Iterator[None]:
    token = active_run_id.set(run_id)
    try:
        yield
    finally:
        active_run_id.reset(token)


class RunReservationDenied(ReservationDenied):
    """The call does not fit the run's remaining budget; the user and funder caps were not the reason."""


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
