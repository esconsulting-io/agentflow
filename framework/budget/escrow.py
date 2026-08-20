"""Atomic Redis admission over PostgreSQL-issued budget capacity.

Redis is the bounded admission plane, never the durable financial authority.
All monetary values are signed 64-bit integers in 1e-8 USD units. One Lua
invocation reserves the complete counter set or changes nothing.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timezone
from decimal import Decimal
import hashlib
import json
from typing import Any
import uuid

from framework.budget.identity import (
    MAX_BUDGET_COUNTERS_PER_OPERATION,
    TenantShardIdentity,
    require_sha256_digest,
)

_MONEY_SCALE = Decimal("100000000")
_MAX_REDIS_INTEGER = 9_223_372_036_854_775_807


def create_budget_redis_client(
    redis_url: str,
    *,
    max_connections: int,
    pool_wait_seconds: float,
    socket_timeout_seconds: float,
) -> Any:
    """Create the fail-closed budget client with bounded connection pressure."""

    if not redis_url:
        raise ValueError("redis_url is required")
    if max_connections <= 0 or pool_wait_seconds <= 0 or socket_timeout_seconds <= 0:
        raise ValueError("Budget Redis pool and timeout settings must be positive")
    import redis.asyncio as aioredis  # type: ignore[import-not-found]

    pool = aioredis.BlockingConnectionPool.from_url(
        redis_url,
        max_connections=max_connections,
        timeout=pool_wait_seconds,
        socket_connect_timeout=socket_timeout_seconds,
        socket_timeout=socket_timeout_seconds,
        decode_responses=True,
    )
    return aioredis.Redis(connection_pool=pool)


_RESERVE_SCRIPT = r"""
local counter_count = (#KEYS - 2) / 3
if counter_count < 1 or counter_count > 16 or counter_count ~= math.floor(counter_count) then
  return {-5, 'invalid_counter_count'}
end

local epoch = redis.call('GET', KEYS[2])
if not epoch or epoch ~= ARGV[3] then
  return {-2, 'epoch_mismatch'}
end

local existing = redis.call('HGET', KEYS[1], 'digest')
if existing then
  if existing == ARGV[1] then return {1, 'existing'} end
  return {-1, 'operation_conflict'}
end

local function normalized_integer(value)
  local normalized = string.gsub(value, '^0+', '')
  if normalized == '' then return '0' end
  return normalized
end

local function less_than(left, right)
  left = normalized_integer(left)
  right = normalized_integer(right)
  if string.len(left) ~= string.len(right) then
    return string.len(left) < string.len(right)
  end
  return left < right
end

for index = 1, counter_count do
  local generation = redis.call('GET', KEYS[2 + index])
  if not generation or generation ~= ARGV[3 + index] then
    return {-3, index, generation or 'missing'}
  end
  if redis.call('EXISTS', KEYS[2 + (counter_count * 2) + index]) == 1 then
    return {-4, index, 'blocked'}
  end
  local available = redis.call('GET', KEYS[2 + counter_count + index]) or '0'
  local requested = ARGV[3 + counter_count + index]
  if less_than(available, requested) then
    return {0, index, available}
  end
end

for index = 1, counter_count do
  local counter_key = ARGV[3 + (counter_count * 2) + index]
  local amount = ARGV[3 + counter_count + index]
  redis.call('DECRBY', KEYS[2 + counter_count + index], amount)
  redis.call('HSET', KEYS[1], 'counter:' .. counter_key, amount)
end
redis.call('HSET', KEYS[1], 'digest', ARGV[1])
redis.call('EXPIRE', KEYS[1], ARGV[2])
return {1, 'reserved'}
"""

_BLOCK_COUNTERS_SCRIPT = r"""
local counter_count = (#KEYS - 1) / 2
if counter_count < 1 or counter_count > 16 or counter_count ~= math.floor(counter_count) then
  return {-5, 'invalid_counter_count'}
end
local epoch = redis.call('GET', KEYS[1])
if not epoch or epoch ~= ARGV[1] then return {-2, 'epoch_mismatch'} end
for index = 1, counter_count do
  local generation = redis.call('GET', KEYS[1 + index])
  if not generation or generation ~= ARGV[1 + index] then
    return {-3, index, generation or 'missing'}
  end
end
for index = 1, counter_count do
  redis.call('SET', KEYS[1 + counter_count + index], ARGV[1 + index], 'EX', ARGV[2 + counter_count])
end
return {1, 'blocked'}
"""

_APPLY_GRANT_SCRIPT = r"""
local existing = redis.call('GET', KEYS[1])
if existing then
  if existing == ARGV[1] then return {1, 'existing'} end
  return {-1, 'grant_conflict'}
end
local epoch = redis.call('GET', KEYS[3])
if not epoch or epoch ~= ARGV[3] then
  return {-2, 'epoch_mismatch'}
end
local generation = redis.call('GET', KEYS[4])
if generation and generation ~= ARGV[4] then
  local old_generation = tonumber(string.match(generation, '^(%d+):'))
  local new_generation = tonumber(string.match(ARGV[4], '^(%d+):'))
  if not old_generation or not new_generation or new_generation <= old_generation then
    return {-3, 'generation_mismatch'}
  end
end
local function retain_until(key, deadline)
  local ttl = redis.call('TTL', key)
  if ttl < 0 then
    redis.call('EXPIREAT', key, deadline)
  else
    redis.call('EXPIREAT', key, deadline, 'GT')
  end
end
redis.call('INCRBY', KEYS[2], ARGV[2])
redis.call('SET', KEYS[4], ARGV[4])
redis.call('SET', KEYS[1], ARGV[1])
retain_until(KEYS[1], ARGV[5])
retain_until(KEYS[2], ARGV[5])
retain_until(KEYS[3], ARGV[5])
retain_until(KEYS[4], ARGV[5])
return {1, 'applied'}
"""

_RECONCILE_SCRIPT = r"""
local counter_count = (#KEYS - 3) / 2
if counter_count < 1 or counter_count > 16 or counter_count ~= math.floor(counter_count) then
  return {-5, 'invalid_counter_count'}
end
local completed = redis.call('GET', KEYS[2])
if completed then
  if completed == ARGV[1] then return {1, 'existing'} end
  return {-1, 'operation_conflict'}
end
local reservation = redis.call('HGET', KEYS[1], 'digest')
if not reservation then return {-4, 'reservation_missing'} end
if reservation ~= ARGV[1] then return {-1, 'operation_conflict'} end
local epoch = redis.call('GET', KEYS[3])
if not epoch or epoch ~= ARGV[3] then return {-2, 'epoch_mismatch'} end

local function normalized_integer(value)
  local normalized = string.gsub(value, '^0+', '')
  if normalized == '' then return '0' end
  return normalized
end

local function less_than(left, right)
  left = normalized_integer(left)
  right = normalized_integer(right)
  if string.len(left) ~= string.len(right) then
    return string.len(left) < string.len(right)
  end
  return left < right
end

for index = 1, counter_count do
  local generation = redis.call('GET', KEYS[3 + index])
  if not generation or generation ~= ARGV[3 + index] then
    return {-3, index, generation or 'missing'}
  end
  local counter_key = ARGV[3 + (counter_count * 2) + index]
  local reserved = redis.call('HGET', KEYS[1], 'counter:' .. counter_key)
  local returned = ARGV[3 + counter_count + index]
  if not reserved or string.sub(returned, 1, 1) == '-' or less_than(reserved, returned) then
    return {-6, index, 'invalid_return'}
  end
end

for index = 1, counter_count do
  redis.call('INCRBY', KEYS[3 + counter_count + index], ARGV[3 + counter_count + index])
end
redis.call('SET', KEYS[2], ARGV[1], 'EX', ARGV[2])
redis.call('DEL', KEYS[1])
return {1, 'reconciled'}
"""

_DRAIN_IDLE_CAPACITY_SCRIPT = r"""
local epoch = redis.call('GET', KEYS[3])
if not epoch or epoch ~= ARGV[1] then
  return {-2, 'epoch_mismatch'}
end
local generation = redis.call('GET', KEYS[2])
if not generation or generation ~= ARGV[2] then
  return {-3, 'generation_mismatch'}
end
if redis.call('EXISTS', KEYS[4]) == 1 then
  return {-4, 'blocked'}
end
local available = tonumber(redis.call('GET', KEYS[1]) or '0')
if available <= 0 then
  return {0, '0'}
end
-- Take the whole remaining balance. Only counters with nothing in flight and
-- no unfolded events are drained, so anything still here is unused; a later
-- request simply refills. Removing it before the authority is told keeps the
-- cap safe if this crashes: capacity nobody can spend is conservative, while
-- the reverse would let the authority lend it twice.
redis.call('DECRBY', KEYS[1], available)
return {1, tostring(available)}
"""

_RELEASE_REFILL_LEASE_SCRIPT = r"""
if redis.call('GET', KEYS[1]) == ARGV[1] then
  return redis.call('DEL', KEYS[1])
end
return 0
"""


class BudgetRedisUnavailable(RuntimeError):
    """Redis outcome is uncertain, so provider invocation must fail closed."""


class BudgetRedisCapacityDenied(RuntimeError):
    """One applicable counter lacks locally granted capacity."""

    def __init__(self, counter_index: int, *, available_units: int) -> None:
        super().__init__("The applicable budget counter has insufficient granted capacity")
        self.counter_index = counter_index
        self.available_units = available_units


class BudgetRedisOperationConflict(RuntimeError):
    """An operation ID was replayed with a different reservation."""


class BudgetRedisGrantConflict(RuntimeError):
    """A grant ID was replayed with a different PostgreSQL proof."""


class BudgetRedisFenceMismatch(RuntimeError):
    """Redis metadata does not match PostgreSQL-authorized fences."""


@dataclass(frozen=True, slots=True)
class BudgetRedisNamespace:
    shard: TenantShardIdentity
    period_start: date
    primary_subject_key: str
    redis_epoch: int

    def __post_init__(self) -> None:
        if self.period_start.day != 1:
            raise ValueError("period_start must be the first UTC calendar day of a month")
        require_sha256_digest(self.primary_subject_key, field_name="primary_subject_key")
        if self.redis_epoch <= 0:
            raise ValueError("redis_epoch must be positive")

    @property
    def hash_tag(self) -> str:
        return "{" + self.shard.environment + ":" + self.shard.tenant_shard_key + ":" + self.primary_subject_key + "}"

    @property
    def prefix(self) -> str:
        return f"agentflow:budget:{self.hash_tag}:{self.period_start.isoformat()}:epoch:{self.redis_epoch}"

    @property
    def epoch_key(self) -> str:
        return f"agentflow:budget:{self.hash_tag}:{self.period_start.isoformat()}:current_epoch"


@dataclass(frozen=True, slots=True)
class RedisCounterReservation:
    counter_key: str
    generation: int
    policy_fingerprint: str
    amount_usd: Decimal

    def __post_init__(self) -> None:
        require_sha256_digest(self.counter_key, field_name="counter_key")
        require_sha256_digest(self.policy_fingerprint, field_name="policy_fingerprint")
        if self.generation <= 0:
            raise ValueError("generation must be positive")
        _decimal_to_units(self.amount_usd)

    @property
    def amount_units(self) -> int:
        return _decimal_to_units(self.amount_usd)


@dataclass(frozen=True, slots=True)
class PostgresCapacityGrant:
    grant_id: uuid.UUID
    counter_key: str
    generation: int
    grant_sequence: int
    policy_fingerprint: str
    amount_usd: Decimal
    proof_digest: str
    expires_at: datetime

    def __post_init__(self) -> None:
        require_sha256_digest(self.counter_key, field_name="counter_key")
        require_sha256_digest(self.policy_fingerprint, field_name="policy_fingerprint")
        require_sha256_digest(self.proof_digest, field_name="proof_digest")
        if self.generation <= 0:
            raise ValueError("generation must be positive")
        if self.grant_sequence <= 0:
            raise ValueError("grant_sequence must be positive")
        _decimal_to_units(self.amount_usd, allow_zero=True)
        if self.expires_at.tzinfo is None or self.expires_at.utcoffset() is None:
            raise ValueError("expires_at must be timezone-aware")

    @property
    def amount_units(self) -> int:
        return _decimal_to_units(self.amount_usd, allow_zero=True)


@dataclass(frozen=True, slots=True)
class BudgetRedisReservationResult:
    idempotent_replay: bool


@dataclass(frozen=True, slots=True)
class BudgetRedisRefillLease:
    key: str
    token: uuid.UUID


def _decimal_to_units(value: Decimal, *, allow_zero: bool = False) -> int:
    if not value.is_finite() or value < 0 or (not allow_zero and value == 0):
        qualifier = "non-negative" if allow_zero else "positive"
        raise ValueError(f"Redis amount must be a finite {qualifier} Decimal")
    scaled = value * _MONEY_SCALE
    if scaled != scaled.to_integral_value():
        raise ValueError("Redis amount supports at most eight decimal places")
    units = int(scaled)
    if units > _MAX_REDIS_INTEGER:
        raise ValueError("Redis amount exceeds the signed 64-bit range")
    return units


def prepare_redis_counter_set(
    counters: tuple[RedisCounterReservation, ...],
) -> tuple[tuple[RedisCounterReservation, ...], str]:
    if not counters or len(counters) > MAX_BUDGET_COUNTERS_PER_OPERATION:
        raise ValueError("Redis admission requires between one and sixteen counters")
    ordered = tuple(sorted(counters, key=lambda counter: counter.counter_key))
    if len({counter.counter_key for counter in ordered}) != len(ordered):
        raise ValueError("Redis budget counters must be unique")
    digest = hashlib.sha256(
        json.dumps(
            [
                [counter.counter_key, counter.generation, counter.policy_fingerprint, counter.amount_units]
                for counter in ordered
            ],
            separators=(",", ":"),
        ).encode()
    ).hexdigest()
    return ordered, digest


def _decode_status(value: object) -> str:
    return value.decode() if isinstance(value, bytes) else str(value)


class RedisBudgetEscrow:
    """Reserve and reconcile an all-or-none counter set through one Redis call."""

    def __init__(self, redis_client: Any) -> None:
        if redis_client is None:
            raise BudgetRedisUnavailable("Redis budget admission is not configured")
        self._redis = redis_client

    async def reserve(
        self,
        *,
        namespace: BudgetRedisNamespace,
        operation_id: uuid.UUID,
        counters: tuple[RedisCounterReservation, ...],
        ttl_seconds: int,
    ) -> BudgetRedisReservationResult:
        if ttl_seconds <= 0:
            raise ValueError("ttl_seconds must be positive")
        ordered, digest = prepare_redis_counter_set(counters)
        operation_key = f"{namespace.prefix}:operation:{operation_id}"
        generation_keys = tuple(f"{namespace.prefix}:counter:{counter.counter_key}:generation" for counter in ordered)
        capacity_keys = tuple(
            f"{namespace.prefix}:generation:{counter.generation}:counter:{counter.counter_key}" for counter in ordered
        )
        blocked_keys = tuple(
            f"{namespace.prefix}:generation:{counter.generation}:counter:{counter.counter_key}:blocked"
            for counter in ordered
        )
        keys = (operation_key, namespace.epoch_key, *generation_keys, *capacity_keys, *blocked_keys)
        arguments: tuple[object, ...] = (
            digest,
            ttl_seconds,
            namespace.redis_epoch,
            *(f"{counter.generation}:{counter.policy_fingerprint}" for counter in ordered),
            *(counter.amount_units for counter in ordered),
            *(counter.counter_key for counter in ordered),
        )
        try:
            result = await self._redis.eval(_RESERVE_SCRIPT, len(keys), *keys, *arguments)
        except Exception as exc:  # noqa: BLE001 - uncertain admission is fail-closed
            raise BudgetRedisUnavailable("Redis budget admission failed") from exc
        if not isinstance(result, (list, tuple)) or len(result) < 2:
            raise BudgetRedisUnavailable("Redis budget admission returned an invalid response")
        code = int(result[0])
        if code == -1:
            raise BudgetRedisOperationConflict("Budget operation conflicts with its prior reservation")
        if code in {-2, -3}:
            raise BudgetRedisFenceMismatch("Redis budget admission fence is stale or unavailable")
        if code in {0, -4}:
            if len(result) < 3:
                raise BudgetRedisUnavailable("Redis budget denial response was incomplete")
            available_units = 0 if code == -4 else int(result[2])
            raise BudgetRedisCapacityDenied(int(result[1]) - 1, available_units=available_units)
        status = _decode_status(result[1])
        if code != 1 or status not in {"reserved", "existing"}:
            raise BudgetRedisUnavailable("Redis budget admission returned an unknown response")
        return BudgetRedisReservationResult(idempotent_replay=status == "existing")

    async def reconcile(
        self,
        *,
        namespace: BudgetRedisNamespace,
        operation_id: uuid.UUID,
        counters: tuple[RedisCounterReservation, ...],
        return_usd_by_counter: dict[str, Decimal],
        ttl_seconds: int,
    ) -> bool:
        """Idempotently return only unused or proven-no-spend reserved capacity."""

        if ttl_seconds <= 0:
            raise ValueError("ttl_seconds must be positive")
        ordered, digest = prepare_redis_counter_set(counters)
        if set(return_usd_by_counter) != {counter.counter_key for counter in ordered}:
            raise ValueError("Redis reconciliation requires exactly one return for every counter")
        return_units: list[int] = []
        for counter in ordered:
            units = _decimal_to_units(return_usd_by_counter[counter.counter_key], allow_zero=True)
            if units > counter.amount_units:
                raise ValueError("Redis reconciliation cannot return more than was reserved")
            return_units.append(units)
        operation_key = f"{namespace.prefix}:operation:{operation_id}"
        completion_key = f"{namespace.prefix}:reconciled:{operation_id}"
        generation_keys = tuple(f"{namespace.prefix}:counter:{counter.counter_key}:generation" for counter in ordered)
        capacity_keys = tuple(
            f"{namespace.prefix}:generation:{counter.generation}:counter:{counter.counter_key}" for counter in ordered
        )
        keys = (operation_key, completion_key, namespace.epoch_key, *generation_keys, *capacity_keys)
        arguments: tuple[object, ...] = (
            digest,
            ttl_seconds,
            namespace.redis_epoch,
            *(f"{counter.generation}:{counter.policy_fingerprint}" for counter in ordered),
            *return_units,
            *(counter.counter_key for counter in ordered),
        )
        try:
            result = await self._redis.eval(_RECONCILE_SCRIPT, len(keys), *keys, *arguments)
        except Exception as exc:  # noqa: BLE001 - uncertain reconciliation stays unavailable
            raise BudgetRedisUnavailable("Redis budget reconciliation failed") from exc
        if not isinstance(result, (list, tuple)) or len(result) < 2:
            raise BudgetRedisUnavailable("Redis budget reconciliation returned an invalid response")
        code = int(result[0])
        if code == -1:
            raise BudgetRedisOperationConflict("Budget reconciliation conflicts with its reservation")
        if code in {-2, -3}:
            raise BudgetRedisFenceMismatch("Budget reconciliation belongs to an inactive fence")
        if code in {-4, -6}:
            raise BudgetRedisUnavailable("Redis reservation cannot be reconciled safely")
        status = _decode_status(result[1])
        if code != 1 or status not in {"reconciled", "existing"}:
            raise BudgetRedisUnavailable("Redis budget reconciliation returned an unknown response")
        return status == "reconciled"

    async def block_counters(
        self,
        *,
        namespace: BudgetRedisNamespace,
        counters: tuple[RedisCounterReservation, ...],
        ttl_seconds: int,
    ) -> None:
        """Atomically hard-stop active counter generations after a pricing breach."""

        if ttl_seconds <= 0:
            raise ValueError("ttl_seconds must be positive")
        ordered, _digest = prepare_redis_counter_set(counters)
        generation_keys = tuple(f"{namespace.prefix}:counter:{counter.counter_key}:generation" for counter in ordered)
        blocked_keys = tuple(
            f"{namespace.prefix}:generation:{counter.generation}:counter:{counter.counter_key}:blocked"
            for counter in ordered
        )
        keys = (namespace.epoch_key, *generation_keys, *blocked_keys)
        arguments: tuple[object, ...] = (
            namespace.redis_epoch,
            *(f"{counter.generation}:{counter.policy_fingerprint}" for counter in ordered),
            ttl_seconds,
        )
        try:
            result = await self._redis.eval(_BLOCK_COUNTERS_SCRIPT, len(keys), *keys, *arguments)
        except Exception as exc:  # noqa: BLE001 - uncertain hard-stop must fail closed upstream
            raise BudgetRedisUnavailable("Redis budget counter hard-stop failed") from exc
        if not isinstance(result, (list, tuple)) or len(result) < 2:
            raise BudgetRedisUnavailable("Redis budget counter hard-stop returned an invalid response")
        code = int(result[0])
        if code in {-2, -3}:
            raise BudgetRedisFenceMismatch("Redis budget counter hard-stop fence is stale")
        if code != 1 or _decode_status(result[1]) != "blocked":
            raise BudgetRedisUnavailable("Redis budget counter hard-stop returned an unknown response")


class RedisBudgetGrantApplier:
    """Apply PostgreSQL-issued capacity through a grant-only Redis identity."""

    def __init__(self, redis_client: Any) -> None:
        if redis_client is None:
            raise BudgetRedisUnavailable("Redis budget grant application is not configured")
        self._redis = redis_client

    async def apply(self, *, namespace: BudgetRedisNamespace, grant: PostgresCapacityGrant) -> bool:
        if grant.expires_at <= datetime.now(timezone.utc):
            raise ValueError("Expired PostgreSQL capacity grants cannot be applied")
        grant_key = f"{namespace.prefix}:grant:{grant.grant_id}"
        capacity_key = f"{namespace.prefix}:generation:{grant.generation}:counter:{grant.counter_key}"
        generation_key = f"{namespace.prefix}:counter:{grant.counter_key}:generation"
        try:
            result = await self._redis.eval(
                _APPLY_GRANT_SCRIPT,
                4,
                grant_key,
                capacity_key,
                namespace.epoch_key,
                generation_key,
                grant.proof_digest,
                grant.amount_units,
                namespace.redis_epoch,
                f"{grant.generation}:{grant.policy_fingerprint}",
                int(grant.expires_at.timestamp()),
            )
        except Exception as exc:  # noqa: BLE001 - uncertain grant state remains fenced
            raise BudgetRedisUnavailable("Redis budget grant application failed") from exc
        if not isinstance(result, (list, tuple)) or len(result) < 2:
            raise BudgetRedisUnavailable("Redis budget grant application returned an invalid response")
        code = int(result[0])
        if code == -1:
            raise BudgetRedisGrantConflict("Budget grant conflicts with its PostgreSQL proof")
        if code in {-2, -3}:
            raise BudgetRedisFenceMismatch("Budget grant does not match the active Redis fence")
        status = _decode_status(result[1])
        if code != 1 or status not in {"applied", "existing"}:
            raise BudgetRedisUnavailable("Redis budget grant application returned an unknown response")
        return status == "applied"

    async def drain_idle_capacity(
        self,
        *,
        namespace: BudgetRedisNamespace,
        counter_key: str,
        generation: str,
        policy_fingerprint: str,
    ) -> int | None:
        """Take back a counter's whole remaining balance, returning the units taken.

        Callers must have established that the counter has nothing in flight and
        no unfolded events, so whatever remains here is capacity that was lent
        and never used.

        Returns ``None`` when this counter is not ours to touch - blocked, or
        fenced onto another epoch or generation - which the epoch path owns.
        Returns ``0`` when the counter is genuinely empty, which is a different
        statement: for a counter with nothing in flight, capacity the authority
        still counts but Redis no longer holds cannot be spent by anyone, and
        the authority is entitled to stop counting it.
        """

        capacity_key = f"{namespace.prefix}:generation:{generation}:counter:{counter_key}"
        generation_key = f"{namespace.prefix}:counter:{counter_key}:generation"
        blocked_key = f"{capacity_key}:blocked"
        try:
            result = await self._redis.eval(
                _DRAIN_IDLE_CAPACITY_SCRIPT,
                4,
                capacity_key,
                generation_key,
                namespace.epoch_key,
                blocked_key,
                namespace.redis_epoch,
                f"{generation}:{policy_fingerprint}",
            )
        except Exception as exc:  # noqa: BLE001 - uncertain drain state leaves capacity lent
            raise BudgetRedisUnavailable("Redis budget capacity drain failed") from exc
        if not isinstance(result, (list, tuple)) or len(result) < 2:
            raise BudgetRedisUnavailable("Redis budget capacity drain returned an invalid response")
        code = int(result[0])
        if code < 0:
            # A fenced, blocked, or superseded counter is recovered by the
            # epoch path, which owns that capacity; do not touch it here.
            return None
        return int(_decode_status(result[1]))


class RedisBudgetRecoveryFence:
    """Publish one PostgreSQL-authorized epoch through a recovery-only identity."""

    def __init__(self, redis_client: Any) -> None:
        if redis_client is None:
            raise BudgetRedisUnavailable("Redis budget recovery is not configured")
        self._redis = redis_client

    async def publish_epoch(self, namespace: BudgetRedisNamespace, *, expires_at: datetime) -> None:
        if expires_at.tzinfo is None or expires_at.utcoffset() is None:
            raise ValueError("expires_at must be timezone-aware")
        if expires_at <= datetime.now(timezone.utc):
            raise ValueError("expires_at must be in the future")
        try:
            await self._redis.set(
                namespace.epoch_key,
                str(namespace.redis_epoch),
                exat=int(expires_at.timestamp()),
            )
        except Exception as exc:  # noqa: BLE001 - recovery uncertainty remains fenced
            raise BudgetRedisUnavailable("Redis budget epoch publication failed") from exc


class RedisBudgetRefillCoordinator:
    """Bound concurrent cold refills without making the lease authoritative."""

    def __init__(self, redis_client: Any) -> None:
        if redis_client is None:
            raise BudgetRedisUnavailable("Redis budget refill coordination is not configured")
        self._redis = redis_client

    async def try_acquire(
        self,
        *,
        namespace: BudgetRedisNamespace,
        counter_keys: tuple[str, ...],
        ttl_seconds: int,
    ) -> BudgetRedisRefillLease | None:
        if ttl_seconds <= 0:
            raise ValueError("ttl_seconds must be positive")
        if not counter_keys or len(counter_keys) > MAX_BUDGET_COUNTERS_PER_OPERATION:
            raise ValueError("Refill coordination requires between one and sixteen counters")
        ordered = tuple(sorted(counter_keys))
        if len(set(ordered)) != len(ordered):
            raise ValueError("Refill coordination counter keys must be unique")
        for counter_key in ordered:
            require_sha256_digest(counter_key, field_name="counter_key")
        set_digest = hashlib.sha256(json.dumps(ordered, separators=(",", ":")).encode()).hexdigest()
        lease = BudgetRedisRefillLease(
            key=f"{namespace.prefix}:refill:{set_digest}",
            token=uuid.uuid4(),
        )
        try:
            acquired = await self._redis.set(
                lease.key,
                str(lease.token),
                nx=True,
                ex=ttl_seconds,
            )
        except Exception as exc:  # noqa: BLE001 - refill coordination is fail-closed
            raise BudgetRedisUnavailable("Redis budget refill lease failed") from exc
        return lease if acquired else None

    async def release(self, lease: BudgetRedisRefillLease) -> None:
        try:
            await self._redis.eval(
                _RELEASE_REFILL_LEASE_SCRIPT,
                1,
                lease.key,
                str(lease.token),
            )
        except Exception as exc:  # noqa: BLE001 - uncertain coordination stays fail-closed
            raise BudgetRedisUnavailable("Redis budget refill lease release failed") from exc


__all__ = [
    "BudgetRedisCapacityDenied",
    "BudgetRedisFenceMismatch",
    "BudgetRedisGrantConflict",
    "BudgetRedisNamespace",
    "BudgetRedisRefillLease",
    "BudgetRedisOperationConflict",
    "BudgetRedisReservationResult",
    "BudgetRedisUnavailable",
    "PostgresCapacityGrant",
    "RedisBudgetEscrow",
    "RedisBudgetGrantApplier",
    "RedisBudgetRecoveryFence",
    "RedisBudgetRefillCoordinator",
    "RedisCounterReservation",
    "create_budget_redis_client",
    "prepare_redis_counter_set",
]
