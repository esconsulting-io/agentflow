"""Bounded, one-funder Redis authority; never initializes missing financial state.

Privileged activation/rebuild, delivery of committed outcomes and provider adoption live outside
this engine. It does no SQL, pricing or provider I/O.
Every script touches at most three same-slot keys and performs constant work.
"""

import asyncio
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, localcontext
import hashlib
from typing import Any, AsyncIterator, Literal
import uuid

from framework.budget.identity import TenantShardIdentity, require_sha256_digest
from framework.utils.redis_pool import RedisClientLimits, build_redis_client

# Integers within Lua's exact range, with the ledger's eight decimal places.
# Reject rather than round. All intermediate arithmetic is checked BEFORE writes.
MAX_UNITS = 2**53 - 1
SCALE = Decimal("100000000")
MAX_COUNTER_USD = Decimal(MAX_UNITS) / SCALE


def usd_units(value: Decimal) -> int:
    if not isinstance(value, Decimal) or not value.is_finite() or value < 0:
        raise ValueError("USD must be a finite non-negative Decimal")
    with localcontext() as ctx:
        ctx.prec = max(32, len(value.as_tuple().digits) + 10)
        units = value * SCALE
        if units > MAX_UNITS or units != units.to_integral_value():
            raise ValueError("USD exceeds exact authority range or eight decimal places")
        return int(units)


class AuthorityUnavailable(RuntimeError):
    """Missing, corrupt, stale or unreachable authority: do not dispatch."""


class RetiredAuthority(AuthorityUnavailable):
    """This closed month's receipts were compacted; replay through the durable ledger."""


class AuthorityConflict(AuthorityUnavailable):
    """A replay disagrees with immutable evidence or delivery ordering."""


class ReservationDenied(RuntimeError):
    """Proven insufficient capacity; distinct from an unavailable authority."""


@dataclass(frozen=True, slots=True)
class FunderFence:
    shard: TenantShardIdentity
    subject_key: str
    period_start: date
    generation: uuid.UUID
    policy_digest: str
    cap_usd: Decimal

    def __post_init__(self) -> None:
        require_sha256_digest(self.subject_key, field_name="subject_key")
        require_sha256_digest(self.policy_digest, field_name="policy_digest")
        if type(self.period_start) is not date or self.period_start.day != 1:
            raise ValueError("period_start must be a UTC calendar-month date")
        if not isinstance(self.generation, uuid.UUID):
            raise ValueError("generation must be a UUID")
        usd_units(self.cap_usd)

    @property
    def prefix(self) -> str:
        identity = ":".join(
            (self.shard.environment, self.shard.tenant_shard_key, self.subject_key, self.period_start.isoformat())
        )
        slot = hashlib.sha256(identity.encode()).hexdigest()
        return f"agentflow:funder:v1:{{{slot}}}"

    @property
    def state_key(self) -> str:
        return f"{self.prefix}:state"

    def attempt_key(self, attempt_id: uuid.UUID) -> str:
        if not isinstance(attempt_id, uuid.UUID):
            raise ValueError("attempt_id must be a UUID")
        return f"{self.prefix}:generation:{self.generation}:attempt:{attempt_id}"

    def correction_key(self, event_id: uuid.UUID) -> str:
        if not isinstance(event_id, uuid.UUID):
            raise ValueError("event_id must be a UUID")
        return f"{self.prefix}:generation:{self.generation}:correction:{event_id}"


@dataclass(frozen=True, slots=True)
class FunderState:
    fence: FunderFence
    settled_usd: Decimal
    reserved_usd: Decimal
    active_attempts: int

    @property
    def available_usd(self) -> Decimal:
        # Actual settlement may exceed its conservative ceiling; record it,
        # retain any other exposure and deny further admission when over cap.
        return max(Decimal(0), self.fence.cap_usd - self.settled_usd - self.reserved_usd)


# Redis Lua has no rollback after a runtime error. Check types, ranges, fences
# and all operands before issuing HSET. Monetary strings never use scientific
# notation; no tonumber arithmetic exceeds MAX_UNITS, even transiently.
_SCRIPT = r"""
local MAX = 9007199254740991
local function integer(raw)
  if not raw or not string.match(raw, '^%d+$') then return nil end
  if #raw > 1 and string.sub(raw, 1, 1) == '0' then return nil end
  if #raw > 16 or (#raw == 16 and raw > '9007199254740991') then return nil end
  return tonumber(raw)
end
local function encoded(number) return string.format('%.0f', number) end
local function persistent_hash(key)
  return redis.call('TYPE', key).ok == 'hash' and redis.call('PTTL', key) == -1
end
local function hash_or_absent(key)
  return redis.call('TYPE', key).ok == 'none' or persistent_hash(key)
end
if not persistent_hash(KEYS[1]) then return {'unavailable', 'state_missing_or_expiring'} end
local blocked = redis.call('HGET', KEYS[1], 'blocked')
if blocked then
  if string.sub(blocked,1,8) == 'retired:' then
    if ARGV[1] ~= 'read' then return {'retired', 'closed_month'} end
  else return {'unavailable', 'recovery_in_progress'} end
end
local s = redis.call('HMGET', KEYS[1], 'schema', 'generation', 'policy', 'cap', 'settled', 'reserved', 'active')
local policy_replay = ARGV[1] == 'policy' and s[3] == ARGV[5] and s[4] == ARGV[6]
if s[1] ~= '1' or s[2] ~= ARGV[2] or
   (not policy_replay and (s[3] ~= ARGV[3] or s[4] ~= ARGV[4])) then
  return {'unavailable', 'fence_mismatch'}
end
local cap, settled, reserved, active = integer(s[4]), integer(s[5]), integer(s[6]), integer(s[7])
if not cap or not settled or not reserved or not active or settled > MAX - reserved then
  return {'unavailable', 'state_corrupt'}
end
local action = ARGV[1]
if action == 'read' then return {'state', s[5], s[6], s[7]} end
if action == 'policy' then
  if not integer(ARGV[6]) then return {'unavailable', 'cap_invalid'} end
  if policy_replay then return {'existing'} end
  if not hash_or_absent(KEYS[2]) then return {'unavailable', 'recovery_guard_corrupt'} end
  local epoch = integer(ARGV[8])
  local prior = redis.call('HGET', KEYS[2], 'epoch')
  if not epoch or epoch == 0 or (prior and (not integer(prior) or integer(prior) >= epoch)) then
    return {'unavailable', 'recovery_epoch_mismatch'}
  end
  -- Fence delayed rebuild BEGIN/PUBLISH/OPEN commands before changing policy.
  redis.call('HSET', KEYS[2], 'epoch', ARGV[8], 'token', ARGV[5], 'generation', ARGV[2], 'until', '0')
  redis.call('HSET', KEYS[1], 'policy', ARGV[5], 'cap', ARGV[6])
  return {'applied'}
end
if not hash_or_absent(KEYS[2]) then return {'unavailable', 'attempt_corrupt'} end
local evidence, amount, outcome = ARGV[5], integer(ARGV[6]), ARGV[7]
if not amount then return {'unavailable', 'amount_invalid'} end
local a = redis.call('HMGET', KEYS[2], 'evidence', 'ceiling', 'phase', 'outcome', 'charge')
if action == 'reserve' then
  if a[1] then
    if a[1] ~= evidence or a[2] ~= ARGV[6] then return {'conflict', 'attempt_digest'} end
    if a[3] ~= 'reserved' then return {'conflict', 'attempt_already_terminal'} end
    return {'existing'}
  end
  if redis.call('EXISTS', KEYS[2]) == 1 then return {'unavailable', 'attempt_corrupt'} end
  local over_cap = settled > cap or reserved > cap - settled or amount > cap - settled - reserved
    or (amount == 0 and cap - settled - reserved <= 0)
  if over_cap then return {'denied', 'capacity'} end
  if amount > MAX - settled - reserved then return {'unavailable', 'overflow'} end
  if active >= 10000 then return {'denied', 'active_attempt_limit'} end
  redis.call('HSET', KEYS[1], 'reserved', encoded(reserved + amount), 'active', encoded(active + 1))
  redis.call('HSET', KEYS[2], 'evidence', evidence, 'ceiling', ARGV[6], 'phase', 'reserved')
  return {'applied'}
end
if not a[1] then
  if action ~= 'release' or amount ~= 0 then return {'unavailable', 'reservation_missing'} end
  if redis.call('EXISTS', KEYS[2]) == 1 then return {'unavailable', 'attempt_corrupt'} end
  -- A durable pre-dispatch rejection may arrive before a delayed reserve.
  -- Retain a terminal fence, without subtracting an unproven reservation.
  redis.call('HSET', KEYS[2], 'evidence', evidence, 'ceiling', '0', 'phase', 'released',
    'outcome', outcome, 'charge', '0', 'terminal_outcome', outcome, 'terminal_charge', '0')
  return {'applied'}
end
local ceiling = integer(a[2])
if not ceiling then return {'unavailable', 'attempt_corrupt'} end
if action == 'correct' then
  if a[3] ~= 'settled' then return {'conflict', 'not_settled'} end
  if not hash_or_absent(KEYS[3]) then return {'unavailable', 'correction_corrupt'} end
  local receipt = redis.call('HMGET', KEYS[3], 'attempt', 'previous', 'outcome', 'charge')
  if receipt[1] then
    if receipt[1] ~= KEYS[2] or receipt[2] ~= evidence or receipt[3] ~= outcome or receipt[4] ~= ARGV[6] then
      return {'conflict', 'correction_digest'}
    end
    return {'existing'}
  end
  if redis.call('EXISTS', KEYS[3]) == 1 then return {'unavailable', 'correction_corrupt'} end
  if a[4] ~= evidence then return {'conflict', 'correction_predecessor'} end
  if outcome == evidence then return {'conflict', 'correction_identity'} end
  local previous = integer(a[5])
  if not previous or previous > settled then return {'unavailable', 'settlement_corrupt'} end
  local remaining = settled - previous
  if amount > MAX - reserved - remaining then return {'unavailable', 'overflow'} end
  redis.call('HSET', KEYS[1], 'settled', encoded(remaining + amount))
  redis.call('HSET', KEYS[2], 'outcome', outcome, 'charge', ARGV[6])
  redis.call('HSET', KEYS[3], 'attempt', KEYS[2], 'previous', evidence, 'outcome', outcome, 'charge', ARGV[6])
  return {'applied'}
end
if action ~= 'settle' and action ~= 'release' then return {'unavailable', 'action_invalid'} end
if a[1] ~= evidence then return {'conflict', 'attempt_digest'} end
local phase = 'settled'
if action == 'release' then
  if amount ~= 0 then return {'conflict', 'release_charge'} end
  phase = 'released'
end
if a[3] ~= 'reserved' then
  local original = redis.call('HMGET', KEYS[2], 'terminal_outcome', 'terminal_charge')
  if a[3] == phase and original[1] == outcome and original[2] == ARGV[6] then return {'existing'} end
  return {'conflict', 'outcome_digest'}
end
if reserved < ceiling or active < 1 then return {'unavailable', 'reservation_corrupt'} end
local remaining = reserved - ceiling
if amount > MAX - settled - remaining then return {'unavailable', 'overflow'} end
redis.call('HSET', KEYS[1], 'settled', encoded(settled + amount), 'reserved', encoded(remaining),
           'active', encoded(active - 1))
redis.call('HSET', KEYS[2], 'phase', phase, 'outcome', outcome, 'charge', ARGV[6],
           'terminal_outcome', outcome, 'terminal_charge', ARGV[6])
return {'applied'}
"""


class FunderRedisAuthority:
    """One instance/pool per application lifespan, shared by all tenant funders.

    No TTLs: expiry must never discard uncertain exposure or a replay receipt.
    Old generations are retired only after a durable replay cutoff is fenced.
    An `existing` reserve is idempotent delivery, NOT permission to call a provider.
    """

    def __init__(self, redis: Any) -> None:
        self.redis = redis
        self._script = redis.register_script(_SCRIPT)

    @classmethod
    @asynccontextmanager
    async def connect(cls, url: str, *, max_connections: int = 16) -> AsyncIterator["FunderRedisAuthority"]:
        """Preload once at startup; connectivity failure blocks readiness.

        Consumers must additionally `read` the required fence before activation:
        successful PING alone is never proof of initialized financial authority.
        """
        if not url or type(max_connections) is not int or not 1 <= max_connections <= 64:
            raise ValueError("Redis URL and a connection bound of 1..64 are required")

        redis = build_redis_client(
            url,
            RedisClientLimits(
                max_connections=max_connections,
                pool_timeout=2,
                socket_timeout=2,
                socket_connect_timeout=2,
                health_check_interval=0,
            ),
        )
        try:
            try:
                async with asyncio.timeout(5):
                    await redis.execute_command("PING")
                    # Managed Redis blocks CONFIG. INFO reports the effective
                    # policy without administrative configuration permission.
                    memory = await redis.info("memory")
                    # Every authority/receipt key is persistent, so volatile-lru
                    # can evict cache keys but not financial evidence. OOM still
                    # fails closed; this does not initialize missing authority.
                    if not isinstance(memory, dict) or memory.get("maxmemory_policy") not in (
                        "noeviction",
                        "volatile-lru",
                    ):
                        raise AuthorityUnavailable("Budget authority requires noeviction or volatile-lru Redis")
                    await redis.script_load(_SCRIPT)
            except Exception as exc:  # noqa: BLE001 - startup uncertainty fails closed
                raise AuthorityUnavailable("Budget Redis startup failed") from exc
            yield cls(redis)
        finally:
            await redis.aclose()

    async def _execute(
        self,
        fence: FunderFence,
        action: str,
        *,
        attempt_id: uuid.UUID | None = None,
        evidence: str = "",
        amount: Decimal = Decimal(0),
        outcome: str = "",
        event_id: uuid.UUID | None = None,
        recovery_epoch: int | None = None,
    ) -> list[str]:
        keys = [fence.state_key]
        if attempt_id is not None:
            keys.append(fence.attempt_key(attempt_id))
        if event_id is not None:
            keys.append(fence.correction_key(event_id))
        if recovery_epoch is not None:
            keys.append(f"{fence.prefix}:recovery")
        args = [
            action,
            str(fence.generation),
            fence.policy_digest,
            str(usd_units(fence.cap_usd)),
            evidence,
            str(usd_units(amount)),
            outcome,
            str(recovery_epoch) if recovery_epoch is not None else "",
        ]
        try:
            async with asyncio.timeout(3):
                result = await self._script(keys=keys, args=args)
        except Exception as exc:  # noqa: BLE001 - a lost reply is uncertain, never a denial or zero
            raise AuthorityUnavailable("Budget Redis operation failed; retry the same evidence") from exc
        if not isinstance(result, list) or not result or not all(isinstance(item, str) for item in result):
            raise AuthorityUnavailable("Invalid Redis authority response")
        if result[0] == "retired":
            raise RetiredAuthority("Closed-month receipts are compacted; use retained ledger evidence")
        if result[0] == "conflict":
            raise AuthorityConflict(result[1])
        if result[0] == "denied":
            raise ReservationDenied(result[1])
        if result[0] not in {"applied", "existing", "state"}:
            raise AuthorityUnavailable("Redis authority is missing, corrupt or fenced")
        return result

    async def read(self, fence: FunderFence) -> FunderState:
        result = await self._execute(fence, "read")
        if len(result) != 4 or result[0] != "state":
            raise AuthorityUnavailable("Invalid authority status response")
        return FunderState(fence, Decimal(result[1]) / SCALE, Decimal(result[2]) / SCALE, int(result[3]))

    async def update_policy(self, previous: FunderFence, target: FunderFence, *, recovery_epoch: int) -> str:
        """CAS a durably authorized policy without resetting spend or receipts.

        The caller must first close old-policy enrollment in PostgreSQL and
        persist this exact transition and a newer recovery epoch for replay. This is not initialization or
        recovery: missing/blocked state still requires the explicit operator.
        Lowering below exposure is allowed; it denies further reservations.
        """
        if (
            previous.shard != target.shard
            or previous.subject_key != target.subject_key
            or previous.period_start != target.period_start
            or previous.generation != target.generation
            or previous.policy_digest == target.policy_digest
        ):
            raise ValueError("Policy update requires the same funder generation and a new policy digest")
        if type(recovery_epoch) is not int or not 1 <= recovery_epoch <= MAX_UNITS:
            raise ValueError("Policy update requires a positive exact recovery epoch")
        return (
            await self._execute(
                previous, "policy", evidence=target.policy_digest, amount=target.cap_usd, recovery_epoch=recovery_epoch
            )
        )[0]

    async def reserve(
        self,
        fence: FunderFence,
        attempt_id: uuid.UUID,
        evidence_digest: str,
        ceiling_usd: Decimal,
    ) -> str:
        require_sha256_digest(evidence_digest, field_name="evidence_digest")
        return (
            await self._execute(fence, "reserve", attempt_id=attempt_id, evidence=evidence_digest, amount=ceiling_usd)
        )[0]

    async def settle(
        self,
        fence: FunderFence,
        attempt_id: uuid.UUID,
        evidence_digest: str,
        outcome_digest: str,
        budget_charge_usd: Decimal,
    ) -> str:
        return await self._terminal(fence, attempt_id, evidence_digest, outcome_digest, budget_charge_usd, "settle")

    async def release(
        self, fence: FunderFence, attempt_id: uuid.UUID, evidence_digest: str, no_spend_digest: str
    ) -> str:
        """Only deliver a committed known-no-spend outcome, never a timeout."""
        return await self._terminal(fence, attempt_id, evidence_digest, no_spend_digest, Decimal(0), "release")

    async def _terminal(
        self,
        fence: FunderFence,
        attempt_id: uuid.UUID,
        evidence_digest: str,
        outcome_digest: str,
        amount: Decimal,
        action: Literal["settle", "release"],
    ) -> str:
        require_sha256_digest(evidence_digest, field_name="evidence_digest")
        require_sha256_digest(outcome_digest, field_name="outcome_digest")
        return (
            await self._execute(
                fence, action, attempt_id=attempt_id, evidence=evidence_digest, amount=amount, outcome=outcome_digest
            )
        )[0]

    async def correct(
        self,
        fence: FunderFence,
        attempt_id: uuid.UUID,
        event_id: uuid.UUID,
        previous_digest: str,
        correction_digest: str,
        corrected_budget_charge_usd: Decimal,
    ) -> str:
        """Deliver a linked committed correction; retry out-of-order predecessors.

        The absolute corrected charge is derived from retained evidence, never
        current prices. The atomic delta preserves every concurrent reservation.
        """
        require_sha256_digest(previous_digest, field_name="previous_digest")
        require_sha256_digest(correction_digest, field_name="correction_digest")
        return (
            await self._execute(
                fence,
                "correct",
                attempt_id=attempt_id,
                event_id=event_id,
                evidence=previous_digest,
                amount=corrected_budget_charge_usd,
                outcome=correction_digest,
            )
        )[0]
