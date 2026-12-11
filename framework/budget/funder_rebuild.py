"""Privileged, generation-fenced reconstruction from captured budget charges.

No model pricing, reporting aggregates, or legacy escrow tables are consulted.
Admission closes before taking a cutoff. Enrollment is forbidden while closed;
outcomes continue committing and deliver after publication, retaining exposure
until then. All Redis I/O happens outside PostgreSQL sessions.
"""

from collections.abc import Sequence
from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal
import hashlib
import json
from typing import Any
import uuid

import sqlalchemy as sa
from sqlalchemy import RowMapping

from framework.billing.canonical_json import canonical_json_digest
from framework.budget.context import BudgetContext
from framework.budget.contributed_context import resolve_scoped_budget_funding
from framework.budget.funder_authority import AuthorityUnavailable, FunderFence, FunderRedisAuthority, usd_units
from framework.budget.funder_delivery import SessionFactory, bounded_session, require_tenant
from framework.budget.funder_opening import opening_settled_in_session
from framework.budget.identity import canonical_budget_subject_key
from framework.budget.policy import require_single_funder_policy
from framework.budget.policy_store import get_active_budget_policy_in_session
from framework.budget.principals import BOT_PRINCIPAL_SQL_PATTERNS
from framework.database.connection import get_current_tenant
from framework.services.scoped_config_override_service import ScopedConfigOverrideService
from framework.utils.redis_scripts import get_redis_script
from framework.utils.validation import is_exact_str

LEASE_SECONDS = 600
PAGE_SIZE = 100
MAX_PAGES = 100


class RebuildPending(AuthorityUnavailable):
    """A bounded invocation checkpointed; explicitly resume the same run."""

    def __init__(self, run_id: uuid.UUID):
        self.run_id = run_id
        super().__init__(f"Rebuild checkpointed, authority closed; resume run {run_id}")


async def require_recovery_role(session: Any) -> None:
    allowed = await session.scalar(
        sa.text("""
        SELECT EXISTS(SELECT 1 FROM pg_roles WHERE rolname='agentflow_budget_recovery'
                      AND pg_has_role(session_user, oid, 'MEMBER'))
    """)
    )
    if not allowed:
        raise PermissionError("Dedicated agentflow_budget_recovery role is required")


def _operator_text(value: str) -> None:
    if type(value) is not str or not is_exact_str(value):
        raise ValueError("Rebuild actor and reason must be nonempty unpadded strings")


# Operator scripts are bounded to one page (<=100 attempts). The live admission
# engine remains constant-work. A Redis-side lease deadline rejects delayed
# commands from an expired DB owner, even after total Redis loss.
_BEGIN = """
local time = redis.call('TIME')
if tonumber(ARGV[4]) <= tonumber(time[1]) then return 'expired' end
local kind = redis.call('TYPE', KEYS[1]).ok
if kind ~= 'none' and kind ~= 'hash' then return 'corrupt' end
local epoch = redis.call('HGET', KEYS[1], 'epoch')
if epoch and tonumber(epoch) > tonumber(ARGV[1]) then return 'stale' end
if epoch and tonumber(epoch) == tonumber(ARGV[1]) then
  if redis.call('HGET', KEYS[1], 'token') == ARGV[2] then
    local until_time = tonumber(redis.call('HGET', KEYS[1], 'until') or '0')
    if tonumber(ARGV[4]) > until_time then redis.call('HSET', KEYS[1], 'until', ARGV[4]) end
    return 'existing'
  end
  return 'stale'
end
local statekind = redis.call('TYPE', KEYS[2]).ok
if statekind ~= 'none' and statekind ~= 'hash' then return 'corrupt' end
redis.call('HSET', KEYS[1], 'epoch', ARGV[1], 'token', ARGV[2], 'generation', ARGV[3], 'until', ARGV[4])
redis.call('HSET', KEYS[2], 'blocked', ARGV[2])
redis.call('HSET', KEYS[3], 'cursor', '0', 'settled', ARGV[6], 'reserved', ARGV[7], 'active', ARGV[8],
  'checksum', ARGV[5])
return 'applied'
"""

_GUARD = """
local time = redis.call('TIME')
if redis.call('TYPE', KEYS[1]).ok ~= 'hash' or redis.call('PTTL', KEYS[1]) ~= -1 then return 'missing_guard' end
if redis.call('HGET', KEYS[1], 'token') ~= ARGV[1] or
   tonumber(redis.call('HGET', KEYS[1], 'until') or '0') <= tonumber(time[1]) then return 'expired' end
if redis.call('TYPE', KEYS[2]).ok ~= 'hash' or redis.call('PTTL', KEYS[2]) ~= -1 then return 'missing_stage' end
"""

_RENEW = """
if redis.call('HGET',KEYS[1],'epoch') ~= ARGV[1]
 or redis.call('HGET',KEYS[1],'token') ~= ARGV[2]
 or redis.call('HGET',KEYS[1],'generation') ~= ARGV[3] then return 'stale' end
if tonumber(ARGV[4]) <= tonumber(redis.call('TIME')[1]) then return 'expired' end
if tonumber(ARGV[4]) > tonumber(redis.call('HGET',KEYS[1],'until') or '0') then
 redis.call('HSET',KEYS[1],'until',ARGV[4])
end
return 'existing'
"""

_PAGE = (
    _GUARD
    + """
local rows = cjson.decode(ARGV[5])
if #rows > 100 then return 'too_many' end
local cursor = redis.call('HGET', KEYS[2], 'cursor')
if cursor == ARGV[3] and redis.call('HGET', KEYS[2], 'checksum') == ARGV[4] then return 'existing' end
if cursor ~= ARGV[2] then return 'cursor_conflict' end
local settled = tonumber(redis.call('HGET', KEYS[2], 'settled'))
local reserved = tonumber(redis.call('HGET', KEYS[2], 'reserved'))
local active = tonumber(redis.call('HGET', KEYS[2], 'active'))
local MAX = 9007199254740991
for i, row in ipairs(rows) do
  local kind = redis.call('TYPE', KEYS[i+2]).ok
  if kind ~= 'none' then return 'receipt_exists' end
  local charge, ceiling = tonumber(row.charge), tonumber(row.ceiling)
  if row.phase == 'reserved' then
    if ceiling > MAX - settled - reserved then return 'overflow' end
    reserved = reserved + ceiling
    active = active + 1
  else
    if charge > MAX - settled - reserved then return 'overflow' end
    settled = settled + charge
  end
end
if active > 10000 then return 'active_limit' end
for i, row in ipairs(rows) do
  redis.call('HSET', KEYS[i+2], 'evidence', row.evidence, 'ceiling', row.ceiling, 'phase', row.phase)
  if row.phase ~= 'reserved' then
    redis.call('HSET', KEYS[i+2], 'outcome', row.outcome, 'charge', row.charge,
      'terminal_outcome', row.terminal_outcome, 'terminal_charge', row.terminal_charge)
  end
end
redis.call('HSET', KEYS[2], 'cursor', ARGV[3], 'checksum', ARGV[4],
  'settled', string.format('%.0f', settled), 'reserved', string.format('%.0f', reserved),
  'active', string.format('%.0f', active))
return 'applied'
"""
)

_PUBLISH = (
    _GUARD
    + """
if redis.call('HGET', KEYS[2], 'checksum') ~= ARGV[2] then return 'checksum_conflict' end
if redis.call('HGET', KEYS[3], 'blocked') ~= ARGV[1] then return 'state_changed' end
local values = redis.call('HMGET', KEYS[2], 'settled', 'reserved', 'active')
redis.call('HSET', KEYS[3], 'schema', '1', 'generation', ARGV[3], 'policy', ARGV[4], 'cap', ARGV[5],
  'settled', values[1], 'reserved', values[2], 'active', values[3], 'blocked', ARGV[1])
return 'applied'
"""
)

_OPEN = (
    _GUARD
    + """
if redis.call('HGET', KEYS[3], 'generation') ~= ARGV[2] then return 'state_changed' end
local blocked = redis.call('HGET', KEYS[3], 'blocked')
if not blocked then return 'existing' end
if blocked ~= ARGV[1] then return 'state_changed' end
redis.call('HDEL', KEYS[3], 'blocked')
return 'applied'
"""
)


async def _run_script(authority: FunderRedisAuthority, script: str, keys: list[str], args: list[Any]) -> None:
    result = await get_redis_script(authority.redis, script)(keys=keys, args=[*args])
    if isinstance(result, bytes):
        result = result.decode()
    if result not in {"applied", "existing"}:
        raise AuthorityUnavailable(f"Privileged funder recovery refused: {result}")


async def _lock_repair_context(
    session: Any,
    fence: FunderFence,
    context: BudgetContext,
    owner_digest: str | None,
) -> None:
    """Operator precondition under scope -> policy -> authority lock order.

    Existing worker/recovery callers retain their captured-fence contract. The
    explicit repair caller additionally fences the inspected owner document.
    """

    if canonical_budget_subject_key(context) != fence.subject_key:
        raise AuthorityUnavailable("Repair context subject changed")
    scope = context.allowance_override_scope or (context.override_path[-1] if context.override_path else None)
    if scope is not None:
        await ScopedConfigOverrideService._lock(session, scope.provider, scope.scope_type, scope.scope_id)
        document = await session.scalar(
            sa.text("""SELECT override_document FROM scoped_config_overrides
            WHERE provider=:provider AND scope_type=:type AND scope_id=:id"""),
            {"provider": scope.provider, "type": scope.scope_type, "id": scope.scope_id},
        )
        if document is None or owner_digest is None or canonical_json_digest(document) != owner_digest:
            raise AuthorityUnavailable("Repair cap owner changed after inspection")
        definition = resolve_scoped_budget_funding(scope=scope, document=document.get("budget", {}))
        if (
            context.funder_subject.identity_key not in {subject.identity_key for subject in definition.subjects}
            or definition.policy_template_id != context.policy_template_id
            or definition.allowance_override_usd != context.allowance_override_usd
        ):
            raise AuthorityUnavailable("Repair scoped funding changed after inspection")
    await session.execute(
        sa.text("SELECT policy_id FROM budget_policy_active WHERE policy_id=:policy FOR UPDATE"),
        {"policy": context.policy_template_id},
    )
    policy = await get_active_budget_policy_in_session(session, policy_id=context.policy_template_id)
    require_single_funder_policy(policy.document)
    cap = (
        context.allowance_override_usd
        if context.allowance_override_usd is not None
        else policy.document.monthly_cap_usd
    )
    if cap != fence.cap_usd:
        raise AuthorityUnavailable("Repair policy cap changed after inspection")


def _require_repair_authority(row: Any, fence: FunderFence, context: BudgetContext) -> None:
    scope = context.allowance_override_scope or (context.override_path[-1] if context.override_path else None)
    if (
        row["generation"] != fence.generation
        or row["status"] not in {"active", "rebuilding"}
        or row["policy_template_id"] != context.policy_template_id
        or row["has_cap_override"] != (context.allowance_override_usd is not None)
        or (row["cap_scope_provider"], row["cap_scope_type"], row["cap_scope_id"])
        != ((scope.provider, scope.scope_type, scope.scope_id) if scope else (None, None, None))
    ):
        raise AuthorityUnavailable("Repair authority changed after inspection")


async def _require_synchronized_clocks(sessions: SessionFactory, authority: FunderRedisAuthority) -> None:
    # Redis and PostgreSQL hosts must have synchronized UTC clocks. Verify the
    # bound before granting a Redis-side operator lease (not a financial TTL).
    before_clock = datetime.now(timezone.utc).timestamp()
    async with bounded_session(sessions) as session:
        database_now = await session.scalar(sa.text("SELECT clock_timestamp()"))
    redis_time = await authority.redis.time()
    after_clock = datetime.now(timezone.utc).timestamp()
    if after_clock - before_clock > 2 or any(
        abs(after_clock - value) > 2 for value in (database_now.timestamp(), float(redis_time[0]))
    ):
        raise AuthorityUnavailable("Rebuild requires PostgreSQL/Redis clock skew below two seconds")


def _replay_page(rows: Sequence[RowMapping]) -> tuple[list[dict[str, Any]], Decimal, Decimal, int]:
    """Return one page's replay payload and its settled, reserved and active totals."""
    payload: list[dict[str, Any]] = []
    settled, reserved, active = Decimal(0), Decimal(0), 0
    for row in rows:
        charge = row["budget_charge_usd"] if row["kind"] is not None else Decimal(0)
        # Delivery applies a release that follows an expiry as a correction
        # of a settled zero; rebuild must reproduce that same attempt state.
        released = row["kind"] == "release" and row["previous_digest"] is None
        phase = "reserved" if row["kind"] is None else "released" if released else "settled"
        payload.append(
            {
                "attempt_id": str(row["attempt_id"]),
                "enrollment_order": row["enrollment_order"],
                "evidence": row["evidence_digest"],
                "ceiling": str(usd_units(row["ceiling_usd"])),
                "phase": phase,
                "charge": str(usd_units(charge)),
                "outcome": row["outcome_digest"],
                "terminal_outcome": row["terminal_digest"],
                "terminal_charge": str(usd_units(row["terminal_charge"] or Decimal(0))),
            }
        )
        if phase == "reserved":
            reserved += row["ceiling_usd"]
            active += 1
        else:
            settled += charge
    return payload, settled, reserved, active


async def rebuild_funder(
    sessions: SessionFactory,
    authority: FunderRedisAuthority,
    fence: FunderFence,
    *,
    actor: str,
    reason: str,
    initial: bool = False,
    resume_run_id: uuid.UUID | None = None,
    max_pages: int = MAX_PAGES,
    expected_context: BudgetContext | None = None,
    expected_cap_owner_digest: str | None = None,
) -> FunderFence:
    """Freeze enrollment, replay a stable cutoff, publish blocked, audit, then open.

    An incomplete run renews unexpired ownership only after saved progress. After an idle
    ten-minute lease expires, recovery requires a newer epoch/generation; no stale
    owner can publish over it. Lost replies replay a page without double charging.
    """
    _operator_text(actor)
    _operator_text(reason)
    if type(max_pages) is not int or not 1 <= max_pages <= MAX_PAGES:
        raise ValueError("Rebuild invocation must contain 1..100 pages")
    tenant = get_current_tenant()
    require_tenant(tenant)
    assert tenant is not None
    token = uuid.uuid4()
    target = fence if initial else replace(fence, generation=uuid.uuid4())
    params = {"subject": fence.subject_key, "period": fence.period_start, "tenant": tenant}
    checkpoint = None
    if resume_run_id is not None:
        checkpoint = await _lock_resumed_rebuild_run(
            sessions,
            fence,
            params=params,
            resume_run_id=resume_run_id,
            actor=actor,
            expected_context=expected_context,
            expected_cap_owner_digest=expected_cap_owner_digest,
        )
        lease_until = checkpoint["lease_until"]
        token = resume_run_id
        target = replace(fence, generation=checkpoint["generation"])
        epoch = checkpoint["epoch"]
        cutoffs = checkpoint
    else:
        epoch, cutoffs, lease_until = await _start_rebuild_run(
            sessions,
            fence,
            target,
            params=params,
            tenant=tenant,
            token=token,
            initial=initial,
            actor=actor,
            reason=reason,
            expected_context=expected_context,
            expected_cap_owner_digest=expected_cap_owner_digest,
        )
    await _require_synchronized_clocks(sessions, authority)
    guard = f"{fence.prefix}:recovery"
    stage = f"{fence.prefix}:generation:{target.generation}:build"
    if checkpoint is not None and checkpoint["completed_at"] is not None:
        # Certification may have committed before the OPEN reply was lost.
        # Never republish that old snapshot: admission/delivery may already have
        # advanced the live state. Only finish the idempotent opening step.
        await _run_script(authority, _OPEN, [guard, stage, target.state_key], [str(token), str(target.generation)])
        return target
    checksum = _opening_checksum(cutoffs)
    await _run_script(
        authority,
        _BEGIN,
        [guard, fence.state_key, stage],
        [
            epoch,
            str(token),
            str(target.generation),
            int(lease_until.timestamp()) - 5,
            checksum,
            usd_units(cutoffs["opening_settled_usd"]),
            0,
            0,
        ],
    )
    cursor, checksum, settled, reserved, active = _replay_start(checkpoint, cutoffs, checksum)
    for _page in range(max_pages):
        async with bounded_session(sessions) as session:
            rows = await _select_replay_page(session, params=params, cutoffs=cutoffs, cursor=cursor)
        if not rows:
            break
        totals = (settled, reserved, active)
        cursor, checksum, (settled, reserved, active) = await _stage_replay_page(
            authority, target, rows, keys=(guard, stage), token=token, cursor=cursor, checksum=checksum, totals=totals
        )
        async with bounded_session(sessions) as session:
            lease_until = await _save_rebuild_checkpoint(
                session,
                target,
                params=params,
                epoch=epoch,
                token=token,
                cutoffs=cutoffs,
                cursor=cursor,
                checksum=checksum,
                totals=(settled, reserved, active),
            )
            await session.commit()
        await _run_script(
            authority,
            _RENEW,
            [guard],
            [str(epoch), str(token), str(target.generation), int(lease_until.timestamp()) - 5],
        )
    else:
        raise RebuildPending(token)
    await _require_stage_matches(authority, stage, checksum=checksum, totals=(settled, reserved, active))
    await _run_script(
        authority,
        _PUBLISH,
        [guard, stage, target.state_key],
        [str(token), checksum, str(target.generation), target.policy_digest, usd_units(target.cap_usd)],
    )
    await _refresh_member_baselines(sessions, authority, target, params=params, tenant=tenant, cutoffs=cutoffs)
    async with bounded_session(sessions) as session:
        certified = await _certify_rebuild(
            session,
            target,
            params=params,
            epoch=epoch,
            token=token,
            cutoffs=cutoffs,
            checksum=checksum,
            totals=(settled, reserved, active),
        )
        await session.commit()
    await _run_script(
        authority, _RENEW, [guard], [str(epoch), str(token), str(target.generation), int(certified.timestamp()) - 5]
    )
    await _run_script(authority, _OPEN, [guard, stage, target.state_key], [str(token), str(target.generation)])
    # Retain the lease until its deadline: an old delayed OPEN must expire before
    # a new owner can close this generation. Ordinary reads do not renew it.
    return target


async def _stage_replay_page(
    authority: FunderRedisAuthority,
    target: FunderFence,
    rows: Sequence[RowMapping],
    *,
    keys: tuple[str, str],
    token: uuid.UUID,
    cursor: Any,
    checksum: str,
    totals: tuple[Any, Any, Any],
) -> tuple[Any, str, tuple[Any, Any, Any]]:
    """Fold one replay page into the running totals and checksum, then stage it in Redis.

    Returns the next cursor, the extended checksum and the updated settled/reserved/active totals.
    """
    guard, stage = keys
    settled, reserved, active = totals
    payload, page_settled, page_reserved, page_active = _replay_page(rows)
    settled += page_settled
    reserved += page_reserved
    active += page_active
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    checksum = hashlib.sha256((checksum + encoded).encode()).hexdigest()
    next_cursor = rows[-1]["enrollment_order"]
    await _run_script(
        authority,
        _PAGE,
        [guard, stage, *[target.attempt_key(row["attempt_id"]) for row in rows]],
        [str(token), cursor, next_cursor, checksum, encoded],
    )
    return next_cursor, checksum, (settled, reserved, active)


def _replay_start(checkpoint: Any, cutoffs: Any, checksum: str) -> tuple[Any, str, Any, Any, Any]:
    """Return the replay cursor, running checksum and settled/reserved/active totals to continue from."""
    cursor = 0
    settled, reserved, active = (
        cutoffs["opening_settled_usd"],
        Decimal(0),
        0,
    )
    if checkpoint is not None:
        cursor = checkpoint["checkpoint_cursor"]
        checksum = checkpoint["checkpoint_checksum"] or checksum
        settled, reserved, active = (
            checkpoint["checkpoint_settled"] if cursor else checkpoint["opening_settled_usd"],
            checkpoint["checkpoint_reserved"] if cursor else Decimal(0),
            checkpoint["checkpoint_active"] if cursor else 0,
        )
    return cursor, checksum, settled, reserved, active


async def _require_stage_matches(
    authority: FunderRedisAuthority, stage: str, *, checksum: str, totals: tuple[Any, Any, Any]
) -> None:
    settled, reserved, active = totals
    stage_values = await authority.redis.hmget(stage, "settled", "reserved", "active", "checksum")
    stage_values = [v.decode() if isinstance(v, bytes) else v for v in stage_values]
    if stage_values != [str(usd_units(settled)), str(usd_units(reserved)), str(active), checksum]:
        raise AuthorityUnavailable("Rebuild stage does not match the durable cutoff checksum and totals")


async def _lock_resumed_rebuild_run(
    sessions: SessionFactory,
    fence: FunderFence,
    *,
    params: dict[str, Any],
    resume_run_id: uuid.UUID,
    actor: str,
    expected_context: BudgetContext | None,
    expected_cap_owner_digest: str | None,
) -> RowMapping:
    """Lock and verify the unexpired run being resumed; return its retained checkpoint."""
    async with bounded_session(sessions) as session:
        await require_recovery_role(session)
        if expected_context is not None:
            await _lock_repair_context(session, fence, expected_context, expected_cap_owner_digest)
        checkpoint = (
            (
                await session.execute(
                    sa.text("""
                    SELECT r.*, a.lease_until, a.policy_digest, a.cap_usd, a.environment, a.shard_key,
                        a.status, a.policy_template_id, a.has_cap_override,
                        a.cap_scope_provider, a.cap_scope_type, a.cap_scope_id,
                        clock_timestamp() AS database_now
                    FROM funder_rebuild_runs r JOIN funder_authorities a USING(subject_key, period_start)
                    WHERE r.run_id=:run AND a.tenant_name=:tenant AND a.subject_key=:subject
                      AND a.period_start=:period AND a.lease_token=r.run_id AND a.generation=r.generation
                      AND a.epoch=r.epoch
                      AND a.opening_revision=r.opening_revision
                      AND a.lease_until > clock_timestamp()+interval '5 seconds'
                    FOR UPDATE OF a
                """),
                    {**params, "run": resume_run_id},
                )
            )
            .mappings()
            .one_or_none()
        )
        if checkpoint is None:
            raise AuthorityUnavailable("Resume requires the current unexpired rebuild lease")
        if expected_context is not None:
            _require_repair_authority(checkpoint, fence, expected_context)
            if checkpoint["actor"] != actor:
                raise AuthorityUnavailable("Repair resume actor differs from retained run")
        if (
            checkpoint["environment"],
            checkpoint["shard_key"],
            checkpoint["policy_digest"],
            checkpoint["cap_usd"],
        ) != (
            fence.shard.environment,
            fence.shard.tenant_shard_key,
            fence.policy_digest,
            fence.cap_usd,
        ):
            raise AuthorityUnavailable("Resume fence differs from the retained run")
    return checkpoint


async def _start_rebuild_run(
    sessions: SessionFactory,
    fence: FunderFence,
    target: FunderFence,
    *,
    params: dict[str, Any],
    tenant: str,
    token: uuid.UUID,
    initial: bool,
    actor: str,
    reason: str,
    expected_context: BudgetContext | None,
    expected_cap_owner_digest: str | None,
) -> tuple[Any, dict[str, Any], Any]:
    """Take a fresh rebuild lease and record its cutoffs; return the epoch, cutoffs and lease deadline."""
    async with bounded_session(sessions) as session:
        await require_recovery_role(session)
        if expected_context is not None:
            await _lock_repair_context(session, fence, expected_context, expected_cap_owner_digest)
        current = await _lock_rebuild_authority(session, params=params)
        if expected_context is not None:
            _require_repair_authority(current, fence, expected_context)
        _require_rebuildable_authority(current, fence, initial=initial)
        epoch = current["epoch"] + 1

        opening = await opening_settled_in_session(
            session,
            tenant=tenant or "",
            subject=fence.subject_key,
            period=fence.period_start,
            include_unscoped=current["include_unscoped"],
        )
        cutoffs = (
            (
                await session.execute(
                    sa.text("""
                SELECT coalesce((SELECT max(enrollment_order) FROM funder_attempt_bindings),0) AS enrollment_cutoff,
                       coalesce((SELECT max(sequence) FROM funder_delivery_events),0) AS event_cutoff
            """),
                    params,
                )
            )
            .mappings()
            .one()
        )
        cutoffs = {**dict(cutoffs), "opening_settled_usd": opening, "opening_revision": current["opening_revision"]}
        lease_until = await session.scalar(
            sa.text("""
                UPDATE funder_authorities SET status='rebuilding', epoch=:epoch, generation=:generation,
                    lease_token=:token, lease_until=clock_timestamp()+make_interval(secs => :seconds)
                WHERE subject_key=:subject AND period_start=:period RETURNING lease_until
            """),
            {**params, "epoch": epoch, "generation": target.generation, "token": token, "seconds": LEASE_SECONDS},
        )
        await session.execute(
            sa.text("""
                INSERT INTO funder_rebuild_runs(run_id, subject_key, period_start, epoch, generation,
                    previous_generation, actor, reason, event_cutoff, enrollment_cutoff,
                    opening_revision, opening_settled_usd)
                VALUES (:token, :subject, :period, :epoch, :generation, :previous, :actor, :reason, :events, :bindings,
                    :opening_revision,:opening_settled_usd)
            """),
            {
                **params,
                "token": token,
                "epoch": epoch,
                "generation": target.generation,
                "previous": current["generation"],
                "actor": actor,
                "reason": reason,
                "events": cutoffs["event_cutoff"],
                "bindings": cutoffs["enrollment_cutoff"],
                "opening_settled_usd": opening,
                "opening_revision": current["opening_revision"],
            },
        )
        await session.commit()
    return epoch, cutoffs, lease_until


async def _lock_rebuild_authority(session: Any, *, params: dict[str, Any]) -> RowMapping:
    return (
        (
            await session.execute(
                sa.text("""
                SELECT generation, epoch, policy_digest, cap_usd, environment, shard_key,
                    include_unscoped, opening_revision,
                    EXISTS(SELECT 1 FROM funder_rebuild_runs r WHERE r.run_id=funder_authorities.lease_token
                        AND r.opening_revision<>funder_authorities.opening_revision) AS opening_changed,
                    status, policy_template_id, has_cap_override, cap_scope_provider, cap_scope_type, cap_scope_id,
                    lease_until > clock_timestamp() AS leased
                FROM funder_authorities WHERE subject_key=:subject AND period_start=:period
                    AND tenant_name=:tenant FOR UPDATE
            """),
                params,
            )
        )
        .mappings()
        .one()
    )


def _require_rebuildable_authority(current: RowMapping, fence: FunderFence, *, initial: bool) -> None:
    if current["leased"] and not current["opening_changed"]:
        raise AuthorityUnavailable("A funder rebuild lease is already held")
    if initial and (current["epoch"] != 0 or current["generation"] != fence.generation):
        raise AuthorityUnavailable("Initialization cannot reuse an existing generation")
    if current["policy_digest"] != fence.policy_digest or current["cap_usd"] != fence.cap_usd:
        raise AuthorityUnavailable("Rebuild cannot silently change captured policy")
    if current["environment"] != fence.shard.environment or current["shard_key"] != fence.shard.tenant_shard_key:
        raise AuthorityUnavailable("Rebuild shard identity differs from durable authority")


def _opening_checksum(cutoffs: Any) -> str:
    return hashlib.sha256(
        json.dumps(
            {
                "schema": "agentflow-funder-checkpoint-v3",
                "opening_revision": cutoffs["opening_revision"],
                "opening_settled_usd": str(cutoffs["opening_settled_usd"]),
            },
            sort_keys=True,
        ).encode()
    ).hexdigest()


async def _select_replay_page(
    session: Any, *, params: dict[str, Any], cutoffs: Any, cursor: Any
) -> Sequence[RowMapping]:
    return (
        (
            await session.execute(
                sa.text("""
                SELECT b.attempt_id, b.enrollment_order, b.evidence_digest, b.ceiling_usd,
                    e.kind, e.previous_digest, e.outcome_digest, e.budget_charge_usd,
                    t.outcome_digest AS terminal_digest, t.budget_charge_usd AS terminal_charge
                FROM funder_attempt_bindings b
                LEFT JOIN LATERAL (SELECT kind, previous_digest, outcome_digest, budget_charge_usd
                    FROM funder_delivery_events WHERE attempt_id=b.attempt_id AND sequence<=:events
                    ORDER BY sequence DESC LIMIT 1) e ON true
                LEFT JOIN LATERAL (SELECT outcome_digest, budget_charge_usd FROM funder_delivery_events
                    WHERE attempt_id=b.attempt_id AND kind IN ('settle','release','expire')
                        AND sequence<=:events ORDER BY sequence LIMIT 1) t ON true
                WHERE b.subject_key=:subject AND b.period_start=:period
                    AND b.enrollment_order>:cursor AND b.enrollment_order<=:bindings
                ORDER BY b.enrollment_order LIMIT :limit
            """),
                {
                    **params,
                    "events": cutoffs["event_cutoff"],
                    "bindings": cutoffs["enrollment_cutoff"],
                    "cursor": cursor,
                    "limit": PAGE_SIZE,
                },
            )
        )
        .mappings()
        .all()
    )


async def _save_rebuild_checkpoint(
    session: Any,
    target: FunderFence,
    *,
    params: dict[str, Any],
    epoch: Any,
    token: uuid.UUID,
    cutoffs: Any,
    cursor: Any,
    checksum: str,
    totals: tuple[Any, Any, Any],
) -> Any:
    """Renew the owned lease and save page progress; return the renewed lease deadline."""
    settled, reserved, active = totals
    lease_until = await session.scalar(
        sa.text("""
                UPDATE funder_authorities SET lease_until=greatest(lease_until,
                    clock_timestamp()+make_interval(secs => :seconds))
                WHERE subject_key=:subject AND period_start=:period AND tenant_name=:tenant
                    AND generation=:generation AND epoch=:epoch AND lease_token=:token
                    AND opening_revision=:opening_revision
                    AND lease_until>clock_timestamp()+interval '5 seconds'
                RETURNING lease_until
            """),
        {
            **params,
            "generation": target.generation,
            "epoch": epoch,
            "token": token,
            "opening_revision": cutoffs["opening_revision"],
            "seconds": LEASE_SECONDS,
        },
    )
    if lease_until is None:
        raise AuthorityUnavailable("Rebuild ownership expired before checkpoint")
    await session.execute(
        sa.text("""
                UPDATE funder_rebuild_runs SET checkpoint_cursor=:cursor, checkpoint_checksum=:checksum,
                    checkpoint_settled=:settled, checkpoint_reserved=:reserved, checkpoint_active=:active
                WHERE run_id=:token AND checkpoint_cursor <= :cursor AND completed_at IS NULL
            """),
        {
            "token": token,
            "cursor": cursor,
            "checksum": checksum,
            "settled": settled,
            "reserved": reserved,
            "active": active,
        },
    )
    return lease_until


async def _refresh_member_baselines(
    sessions: SessionFactory,
    authority: FunderRedisAuthority,
    target: FunderFence,
    *,
    params: dict[str, Any],
    tenant: str,
    cutoffs: Any,
) -> None:
    async with bounded_session(sessions) as session:
        member_refresh = (
            (
                await session.execute(
                    sa.text("""
            WITH uncovered AS (
                SELECT p.evidence #>> '{dispatch_evidence,funding,principal_type}' AS principal_type,
                    p.evidence #>> '{dispatch_evidence,funding,user_id}' AS user_id,
                    p.evidence #>> '{dispatch_evidence,funding,run_budget,run_id}' AS run_id
                FROM funder_delivery_events e JOIN funder_attempt_bindings b USING(attempt_id)
                JOIN provider_attempt_evidence p USING(attempt_id)
                JOIN funder_authorities a USING(subject_key,period_start)
                WHERE a.tenant_name=:tenant AND b.subject_key=:subject AND b.period_start=:period
                    AND e.sequence>a.replay_cutoff AND e.sequence<=:cutoff AND e.delivered_generation IS NULL
            ) SELECT (
                :opening_revision>0 OR EXISTS(SELECT FROM historical_exposure_holds
                    WHERE tenant_name=:tenant AND subject_key=:subject AND period_start=:period
                    UNION ALL SELECT FROM historical_exposure_exclusions
                    WHERE tenant_name=:tenant AND subject_key=:subject AND period_start=:period)
                OR EXISTS(SELECT FROM uncovered WHERE principal_type='human'
                    OR (principal_type='service' AND user_id LIKE ANY(CAST(:bot_patterns AS text[]))))
            ) AS users, EXISTS(SELECT FROM uncovered WHERE run_id IS NOT NULL) AS runs
        """),
                    {
                        **params,
                        "cutoff": cutoffs["event_cutoff"],
                        "opening_revision": cutoffs["opening_revision"],
                        "bot_patterns": BOT_PRINCIPAL_SQL_PATTERNS,
                    },
                )
            )
            .mappings()
            .one()
        )
    # Advancing the replay cutoff acknowledges these outcomes for every member
    # projection too. Publish their SQL baselines before READY, or an old-month
    # correction can disappear from user/run accounting without another delivery.
    from framework.budget.user_reconciliation import (  # noqa: PLC0415  # LAYER-1: cycle via framework.budget.user_reconciliation
        reconcile_runs,
        reconcile_users,
    )

    if member_refresh["users"] and not await reconcile_users(
        sessions, authority, tenant_id=tenant, shard=target.shard, period_start=target.period_start
    ):
        raise AuthorityUnavailable("User baseline changed before funder recovery")
    if member_refresh["runs"] and not await reconcile_runs(sessions, authority, tenant_id=tenant, shard=target.shard):
        raise AuthorityUnavailable("Run baseline changed before funder recovery")


async def _certify_rebuild(
    session: Any,
    target: FunderFence,
    *,
    params: dict[str, Any],
    epoch: Any,
    token: uuid.UUID,
    cutoffs: Any,
    checksum: str,
    totals: tuple[Any, Any, Any],
) -> Any:
    """Activate the rebuilt generation under its lease and record the run's totals; return the lease deadline."""
    settled, reserved, active = totals
    # Generation CAS: a late worker cannot certify a replacement's state.
    certified = await session.scalar(
        sa.text("""
            UPDATE funder_authorities SET status='active', replay_cutoff=:cutoff,
                lease_until=greatest(lease_until,clock_timestamp()+make_interval(secs => :seconds))
            WHERE subject_key=:subject AND period_start=:period AND tenant_name=:tenant
                AND generation=:generation AND epoch=:epoch AND lease_token=:token
                AND opening_revision=:opening_revision
                AND lease_until > clock_timestamp()+interval '5 seconds' RETURNING lease_until
        """),
        {
            **params,
            "generation": target.generation,
            "epoch": epoch,
            "token": token,
            "cutoff": cutoffs["event_cutoff"],
            "opening_revision": cutoffs["opening_revision"],
            "seconds": LEASE_SECONDS,
        },
    )
    if certified is None:
        raise AuthorityUnavailable("Rebuild lease or generation changed before certification")
    await session.execute(
        sa.text("""
            UPDATE funder_rebuild_runs SET completed_at=now(), checksum=:checksum,
                settled_usd=:settled, reserved_usd=:reserved, active_attempts=:active
            WHERE run_id=:token AND completed_at IS NULL
        """),
        {"token": token, "checksum": checksum, "settled": settled, "reserved": reserved, "active": active},
    )
    return certified
