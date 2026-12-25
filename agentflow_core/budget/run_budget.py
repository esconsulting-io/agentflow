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

from agentflow_core.budget.funder_authority import ReservationDenied
from agentflow_core.budget.identity import TenantShardIdentity
from agentflow_core.budget.user_redis import MemberRedisCounter
from agentflow_core.plugins.budget_context import RunBudget


class RunReservationDenied(ReservationDenied):
    """The run's settled spend has reached its cap; the user and funder caps were not the reason."""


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
