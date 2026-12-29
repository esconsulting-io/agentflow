"""Member exposure projections. The recovery worker publishes baselines from history;
admission opens only a provably unused projection empty (``framework.budget.member_first_use``).

One Lua engine serves the tenant-month user projection and the tenant run
projection (``framework.budget.run_budget``). A complete baseline establishes
zero for new members without a first-chat ledger scan. Missing projection keys
are unavailable, never zero. Snapshot CAS uses an opaque revision changed on
every mutation, including zero-charge outcomes.
"""

import asyncio
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
import hashlib
import json
import time
from typing import Any, ClassVar, Protocol
import uuid

from redis.exceptions import RedisError

from agentflow_core.budget.funder_authority import AuthorityConflict, AuthorityUnavailable, ReservationDenied
from agentflow_core.budget.identity import TenantShardIdentity, require_sha256_digest
from agentflow_core.utils.redis_scripts import get_redis_script
from agentflow_core.utils.usd import usd_units

_RESERVATION_WAIT_SECONDS = 20


class MemberProjectionMissing(AuthorityUnavailable):
    """No published projection exists for this counter's scope; nothing has been reserved."""


class UserReservationDenied(ReservationDenied):
    """The user's own cap, not the funder's, has no capacity for this reservation."""


@dataclass(frozen=True)
class UserCounter:
    shard: TenantShardIdentity
    period_start: date
    user_id: str

    @property
    def prefix(self) -> str:
        if not self.user_id or self.period_start.day != 1:
            raise ValueError("User counter requires identity and a calendar month")
        identity = json.dumps([self.shard.environment, self.shard.tenant_shard_key, self.period_start.isoformat()])
        return "agentflow:users:v1:{" + hashlib.sha256(identity.encode()).hexdigest() + "}"

    @property
    def member_key(self) -> str:
        return hashlib.sha256(self.user_id.encode()).hexdigest()


_OPERATE = r"""
local MAX = 9007199254740991
local function number(s)
  if type(s) ~= 'string' or not string.match(s,'^%d+$') or #s > 16 then return nil end
  if #s == 16 and s > '9007199254740991' then return nil end
  return tonumber(s)
end
local function enc(n) return string.format('%.0f',n) end
for i=1,3 do
  if redis.call('TYPE',KEYS[i]).ok ~= 'hash' or redis.call('PTTL',KEYS[i]) ~= -1 then
    return {'unavailable','user_projection_missing'}
  end
end
local rev=redis.call('HGET',KEYS[1],'revision')
if not rev or rev == '' or redis.call('HGET',KEYS[2],'_schema') ~= '1' or
  redis.call('HGET',KEYS[3],'_schema') ~= '1' then return {'unavailable','user_projection_corrupt'} end
local function balance(member)
local raw=redis.call('HGET',KEYS[2],member)
local settled,reserved=0,0
if raw then
  local ok,u=pcall(cjson.decode,raw)
  if not ok or type(u) ~= 'table' or #u ~= 2 then return {'unavailable','user_balance_corrupt'} end
  settled,reserved=number(u[1]),number(u[2])
  if not settled or not reserved or settled > MAX-reserved then return {'unavailable','user_balance_corrupt'} end
end
return {enc(settled),enc(reserved)}
end
if ARGV[1] == 'read_many' then
  local result={'states',rev}
  for i=2,#ARGV do
    local b=balance(ARGV[i])
    if b[1] == 'unavailable' then return b end
    result[#result+1]=b[1]
    result[#result+1]=b[2]
  end
  return result
end
local b=balance(ARGV[2])
if b[1] == 'unavailable' then return b end
local settled,reserved=tonumber(b[1]),tonumber(b[2])
if ARGV[1] == 'read' then return {'state',rev,enc(settled),enc(reserved)} end
local amount,cap,seq=number(ARGV[5]),number(ARGV[6]),number(ARGV[7])
if not amount or not cap or not seq then return {'unavailable','user_operand_invalid'} end
local a=nil
local raw=redis.call('HGET',KEYS[3],ARGV[3])
if raw then
  local ok,d=pcall(cjson.decode,raw)
  if not ok or type(d) ~= 'table' or #d ~= 5 then return {'unavailable','user_attempt_corrupt'} end
  a=d
  if not number(a[3]) or not number(a[4]) or not number(a[5]) then return {'unavailable','user_attempt_corrupt'} end
  if a[1] ~= ARGV[2] or a[2] ~= ARGV[4] then return {'conflict','user_attempt_digest'} end
end
if ARGV[1] == 'reserve' then
  if a then
    if a[3] ~= ARGV[5] then return {'conflict','user_attempt_ceiling'} end
    if a[4] ~= '0' then return {'conflict','user_attempt_terminal'} end
    if settled > cap or reserved > cap-settled then
      if ARGV[8] ~= 'observe' then return {'denied','user_capacity'} end
      return {'applied_over_cap'}
    end
    return {'existing'}
  end
  local over=settled > cap or reserved > cap-settled or amount > cap-settled-reserved
    or (amount == 0 and cap-settled-reserved <= 0)
  if over and ARGV[8] ~= 'observe' then return {'denied','user_capacity'} end
  if amount > MAX-settled-reserved then return {'unavailable','user_overflow'} end
  redis.call('HSET',KEYS[3],ARGV[3],cjson.encode({ARGV[2],ARGV[4],ARGV[5],'0','0'}))
  redis.call('HSET',KEYS[2],ARGV[2],cjson.encode({enc(settled),enc(reserved+amount)}))
  redis.call('HSET',KEYS[1],'revision',ARGV[9])
  if over then return {'applied_over_cap'} end
  return {'applied'}
end
if ARGV[1] ~= 'outcome' or seq == 0 then return {'unavailable','user_action_invalid'} end
if not a then
  if amount ~= 0 then return {'unavailable','user_reservation_missing'} end
  a={ARGV[2],ARGV[4],'0','0','0'}
end
local prior=number(a[4])
if prior > seq then return {'existing'} end
if prior == seq then
  if a[5] ~= ARGV[5] then return {'conflict','user_outcome_amount'} end
  return {'existing'}
end
local old_charge,old_hold=number(a[5]),0
if prior == 0 then old_hold=number(a[3]) end
if old_charge > settled or old_hold > reserved then return {'unavailable','user_exposure_corrupt'} end
local remaining=settled-old_charge
if amount > MAX-remaining-(reserved-old_hold) then return {'unavailable','user_overflow'} end
redis.call('HSET',KEYS[3],ARGV[3],cjson.encode({ARGV[2],ARGV[4],a[3],ARGV[7],ARGV[5]}))
redis.call('HSET',KEYS[2],ARGV[2],cjson.encode({enc(remaining+amount),enc(reserved-old_hold)}))
redis.call('HSET',KEYS[1],'revision',ARGV[9])
return {'applied'}
"""

_PUBLISH = r"""
local current=redis.call('HGET',KEYS[1],'revision') or ''
if current ~= ARGV[1] then return 0 end
for i=4,6 do
  if redis.call('TYPE',KEYS[i]).ok ~= 'hash' or redis.call('HLEN',KEYS[i]) ~= tonumber(ARGV[i-2]) then return 0 end
end
for i=1,3 do
  redis.call('RENAME',KEYS[i+3],KEYS[i])
  redis.call('PERSIST',KEYS[i])
end
redis.call('DEL',KEYS[7])
return 1
"""


class MemberCounter(Protocol):
    @property
    def prefix(self) -> str: ...

    @property
    def member_key(self) -> str: ...


class MemberRedisCounter:
    """Atomic per-member hold/settle engine; subclasses name the member and its denial."""

    label: ClassVar[str]
    denied: ClassVar[type[ReservationDenied]]

    def __init__(self, redis: Any):
        self.redis = redis

    async def read_many(
        self, counter: MemberCounter, member_keys: list[str]
    ) -> tuple[str, list[tuple[Decimal, Decimal]]]:
        """Read one bounded page under a single healthy baseline; never request recovery on GET."""
        if len(member_keys) > 500:
            raise ValueError("At most 500 members may be read together")
        for key in member_keys:
            require_sha256_digest(key, field_name="member key")
        try:
            result = await get_redis_script(self.redis, _OPERATE)(
                keys=[counter.prefix + ":state", counter.prefix + ":users", counter.prefix + ":attempts"],
                args=["read_many", *member_keys],
            )
        except RedisError as exc:
            raise AuthorityUnavailable(f"{self.label.capitalize()} Redis operation unavailable") from exc
        if not isinstance(result, list) or len(result) != 2 + 2 * len(member_keys) or result[0] != "states":
            raise AuthorityUnavailable(f"{self.label.capitalize()} projection is missing, corrupt or unavailable")
        return result[1], [
            (Decimal(result[index]) / 100000000, Decimal(result[index + 1]) / 100000000)
            for index in range(2, len(result), 2)
        ]

    async def _operate(self, counter: MemberCounter, action: str, *args: str) -> list[str]:
        try:
            result = await get_redis_script(self.redis, _OPERATE)(
                keys=[counter.prefix + ":state", counter.prefix + ":users", counter.prefix + ":attempts"],
                args=[action, counter.member_key, *args],
            )
        except RedisError as exc:
            raise AuthorityUnavailable(f"{self.label.capitalize()} Redis operation unavailable") from exc
        if result[0] == "unavailable":
            # Ask the existing worker lane to recover promptly, not only at the
            # hourly audit. This is not a request-path baseline or ledger read.
            with suppress(RedisError):
                await self.redis.hset(counter.prefix + ":recovery", "requested", "1")
            if result[1] == "user_projection_missing":
                raise MemberProjectionMissing(self._reason(result[1]))
            raise AuthorityUnavailable(self._reason(result[1]))
        if result[0] == "conflict":
            raise AuthorityConflict(self._reason(result[1]))
        if result[0] == "denied":
            raise self.denied(self._reason(result[1]))
        return result

    def _reason(self, reason: str) -> str:
        # The engine names its reasons for the user projection it began as.
        return self.label + reason.removeprefix("user")

    async def revision(self, counter: MemberCounter) -> str | None:
        return await self.redis.hget(counter.prefix + ":state", "revision")

    async def read(self, counter: MemberCounter) -> tuple[str, Decimal, Decimal]:
        result = await self._operate(counter, "read")
        return result[1], Decimal(result[2]) / 100000000, Decimal(result[3]) / 100000000

    async def admit(
        self, counter: MemberCounter, attempt_id: uuid.UUID, digest: str, ceiling: Decimal, cap: Decimal
    ) -> str:
        """Reserve the captured ceiling before dispatch."""

        async def settled() -> Decimal:
            return (await self.read(counter))[1]

        return await reserve_when_available(
            lambda: self.reserve(counter, attempt_id, digest, ceiling, cap), settled, ceiling, cap
        )

    async def reserve(
        self,
        counter: MemberCounter,
        attempt_id: uuid.UUID,
        digest: str,
        ceiling: Decimal,
        cap: Decimal,
        *,
        enforce: bool = True,
    ) -> str:
        require_sha256_digest(digest, field_name="attempt digest")
        return (
            await self._operate(
                counter,
                "reserve",
                str(attempt_id),
                digest,
                str(usd_units(ceiling)),
                str(usd_units(cap)),
                "0",
                "enforce" if enforce else "observe",
                uuid.uuid4().hex,
            )
        )[0]

    async def outcome(
        self,
        counter: MemberCounter,
        attempt_id: uuid.UUID,
        digest: str,
        sequence: int,
        charge: Decimal,
    ) -> str:
        require_sha256_digest(digest, field_name="attempt digest")
        if type(sequence) is not int or not 0 < sequence < 2**53:
            raise ValueError("Outcome requires a positive exact durable sequence")
        return (
            await self._operate(
                counter,
                "outcome",
                str(attempt_id),
                digest,
                str(usd_units(charge)),
                "0",
                str(sequence),
                "enforce",
                uuid.uuid4().hex,
            )
        )[0]

    async def publish(
        self,
        counter: MemberCounter,
        *,
        expected_revision: str | None,
        balances: dict[str, tuple[Decimal, Decimal]],
        attempts: dict[str, tuple[str, str, str, str, str]],
    ) -> bool:
        """Complete projection CAS. Attempts: member hash,digest,ceiling,sequence,charge."""
        users = {"_schema": "1"}
        holds: dict[str, int] = {}
        charges: dict[str, int] = {}
        journal = {"_schema": "1"}
        for key, values in attempts.items():
            uuid.UUID(key)
            user, digest, ceiling, sequence, charge = values
            require_sha256_digest(user, field_name="member key")
            require_sha256_digest(digest, field_name="attempt digest")
            for value in (ceiling, sequence, charge):
                if not value.isascii() or not value.isdigit() or not 0 <= int(value) < 2**53:
                    raise ValueError("Invalid snapshot operand")
            if int(sequence) == 0:
                if int(charge):
                    raise ValueError("Unsettled attempt has a charge")
                holds[user] = holds.get(user, 0) + int(ceiling)
            else:
                charges[user] = charges.get(user, 0) + int(charge)
            journal[key] = json.dumps(values)
        for user, (settled, reserved) in balances.items():
            require_sha256_digest(user, field_name="member key")
            s, r = usd_units(settled), usd_units(reserved)
            if s + r >= 2**53 or r != holds.pop(user, 0) or s < charges.pop(user, 0):
                raise ValueError("Snapshot exposure disagrees with its journal")
            users[user] = json.dumps([str(s), str(r)])
        if holds or charges:
            raise ValueError("Snapshot journal has no member balance")
        token = uuid.uuid4().hex
        live = [counter.prefix + suffix for suffix in (":state", ":users", ":attempts")]
        staged = [key + ":stage:" + token for key in live]
        try:
            for key, mapping in zip(staged, ({"revision": token}, users, journal), strict=True):
                items = list(mapping.items())
                for start in range(0, len(items), 100):
                    pipe = self.redis.pipeline(transaction=True)
                    pipe.hset(key, mapping=dict(items[start : start + 100]))
                    pipe.expire(key, 60)
                    await pipe.execute()
            return bool(
                await get_redis_script(self.redis, _PUBLISH)(
                    keys=[*live, *staged, counter.prefix + ":recovery"],
                    args=[expected_revision or "", 1, len(users), len(journal)],
                )
            )
        except RedisError as exc:
            raise AuthorityUnavailable(f"{self.label.capitalize()} snapshot publication unavailable") from exc


class UserRedisCounter(MemberRedisCounter):
    label = "user"
    denied = UserReservationDenied


async def reserve_when_available(
    reserve: Callable[[], Awaitable[str]],
    read_settled: Callable[[], Awaitable[Decimal]],
    ceiling: Decimal,
    cap: Decimal,
) -> str:
    # Sibling calls release unused headroom at settlement. Only retry admission,
    # never a provider call, and bound the wait for unresolved charges.
    deadline = time.monotonic() + _RESERVATION_WAIT_SECONDS
    last_settled = None
    delay = 0.25
    while True:
        try:
            return await reserve()
        except ReservationDenied:
            settled = await read_settled()
            if settled >= cap or settled + ceiling > cap:
                raise
            # Bound inactivity, not the length of a queue that is still draining.
            now = time.monotonic()
            if last_settled is not None and settled > last_settled:
                deadline = now + _RESERVATION_WAIT_SECONDS
                delay = 0.25
            last_settled = settled
            remaining = deadline - now
            if remaining <= 0:
                raise
            await asyncio.sleep(min(delay, remaining))
            delay = min(delay * 2, 2.0)
