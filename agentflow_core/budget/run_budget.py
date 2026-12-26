"""Optional per-run spend cap: a third admission counter beside the user and funder caps.

A run (for example an evaluation run) may carry a cap. Every provider call made
under it, by any agent turn, is registered on one tenant-wide run projection
before dispatch. The run reserves the same worst-case price as monthly
admission and replaces it with the charge at settlement.

The projection is rebuilt from the same attempt bindings and delivery events as
the user and funder counters; there is no run spend ledger. It is tenant-wide,
not per month, so a run that crosses a month boundary keeps one counter.
"""

import asyncio
from dataclasses import dataclass
from decimal import Decimal
import hashlib
import json
import time
import uuid

from agentflow_core.budget.funder_authority import ReservationDenied
from agentflow_core.budget.identity import TenantShardIdentity
from agentflow_core.budget.user_redis import MemberRedisCounter
from agentflow_core.plugins.budget_context import RunBudget

_RESERVATION_WAIT_SECONDS = 20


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

    async def admit(
        self, counter: RunCounter, attempt_id: uuid.UUID, digest: str, budget: RunBudget, ceiling: Decimal
    ) -> str:
        """Reserve the captured ceiling before dispatch."""
        # Sibling calls release unused headroom at settlement. Only retry admission,
        # never a provider call, and bound the wait for unresolved charges.
        deadline = time.monotonic() + _RESERVATION_WAIT_SECONDS
        delay = 0.25
        while True:
            try:
                return await self.reserve(counter, attempt_id, digest, ceiling, budget.cap_usd)
            except RunReservationDenied:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise
                _, settled, _ = await self.read(counter)
                if settled >= budget.cap_usd or settled + ceiling > budget.cap_usd:
                    raise
                await asyncio.sleep(min(delay, remaining))
                delay = min(delay * 2, 2.0)
