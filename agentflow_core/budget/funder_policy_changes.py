"""Replayable cap changes: fence enrollment, update Redis, certify the same epoch."""

import asyncio
from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal
import time
import uuid

import sqlalchemy as sa

from agentflow_core.budget.active_policy import get_active_budget_policy_in_session
from agentflow_core.budget.contributed_context import resolve_scoped_budget_funding
from agentflow_core.budget.funder_authority import AuthorityUnavailable, FunderFence, FunderRedisAuthority
from agentflow_core.budget.funder_delivery import SessionFactory, bounded_session, fence_from_row, require_tenant
from agentflow_core.budget.funder_rebuild import LEASE_SECONDS, RebuildPending, _operator_text, rebuild_funder
from agentflow_core.budget.identity import BudgetPeriod, canonical_budget_subject_key, canonical_budget_subject_key_for
from agentflow_core.database.connection import get_current_tenant
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.plugins.budget_context import BudgetContext
from agentflow_core.usage_contracts.canonical_json import canonical_json_digest
from agentflow_core.utils.usd import usd_units

POLICY_RECOVERY_ACTOR = "agentflow-funder-policy-delivery"
logger = get_logger()


async def prepare_scoped_cap_changes_in_session(
    session, *, scope, document: dict, actor: str, reason: str
) -> tuple[uuid.UUID, ...]:
    """Fence the scope owner's funders in the same transaction as its override.

    The extension maps identities without I/O. Policy heads are locked before
    authority rows, in the same order used by template edits and cutover.
    """

    definition = resolve_scoped_budget_funding(scope=scope, document=document)
    tenant = get_current_tenant()
    require_tenant(tenant)
    head = await session.scalar(
        sa.text("SELECT policy_id FROM budget_policy_active WHERE policy_id=:policy FOR UPDATE"),
        {"policy": definition.policy_template_id},
    )
    if head is None:
        raise AuthorityUnavailable("Scoped cap edit requires a provisioned budget policy")
    policy = await get_active_budget_policy_in_session(session, policy_id=definition.policy_template_id)
    cap = definition.allowance_override_usd
    has_override = cap is not None
    if cap is None:
        cap = policy.document.monthly_cap_usd
    subjects = [
        canonical_budget_subject_key_for(subject, context_provider=scope.provider) for subject in definition.subjects
    ]
    rows = (
        (
            await session.execute(
                sa.text("""
            SELECT * FROM funder_authorities WHERE tenant_name=:tenant AND subject_key=ANY(:subjects)
                AND status<>'retired' AND period_start>=date_trunc('month',now() AT TIME ZONE 'UTC')::date
            ORDER BY subject_key,period_start LIMIT 33 FOR UPDATE
            """),
                {"tenant": tenant, "subjects": subjects},
            )
        )
        .mappings()
        .all()
    )
    if len(rows) > 32:
        raise AuthorityUnavailable("Scoped cap edit exceeds the bounded authority window")
    changes = []
    for row in rows:
        if row["policy_template_id"] != definition.policy_template_id or row["status"] != "active":
            raise AuthorityUnavailable("Scoped funder is recovering or has a different policy source; retry the edit")
        if row["cap_usd"] == cap and row["has_cap_override"] == has_override:
            continue
        changes.append(
            await prepare_funder_policy_change_in_session(
                session,
                previous=fence_from_row(row),
                cap_usd=cap,
                actor=actor,
                reason=reason,
            )
        )
        await session.execute(
            sa.text("""UPDATE funder_authorities SET has_cap_override=:override
                WHERE tenant_name=:tenant AND subject_key=:subject AND period_start=:period"""),
            {"tenant": tenant, "subject": row["subject_key"], "period": row["period_start"], "override": has_override},
        )
    return tuple(changes)


async def finish_context_policy_change(
    sessions: SessionFactory, authority: FunderRedisAuthority, context: BudgetContext
) -> None:
    """Best-effort synchronous completion after an authorized edit has committed.

    Failures remain durable and the dedicated financial worker retries them;
    callers must report synchronization pending rather than undoing the edit.
    """
    tenant = get_current_tenant()
    require_tenant(tenant)
    async with bounded_session(sessions) as session:
        change_id = await session.scalar(
            sa.text("""
            SELECT c.change_id FROM funder_policy_changes c JOIN funder_authorities a USING(subject_key,period_start)
            WHERE a.tenant_name=:tenant AND a.subject_key=:subject AND a.period_start=:period
                AND a.lease_token=c.change_id AND a.epoch=c.epoch AND c.applied_at IS NULL
                AND a.status='rebuilding'
        """),
            {
                "tenant": tenant,
                "subject": canonical_budget_subject_key(context),
                "period": BudgetPeriod.from_instant(datetime.now(timezone.utc)).period_start,
            },
        )
    if change_id is not None:
        await deliver_funder_policy_change(sessions, authority, change_id=change_id)


async def prepare_template_cap_changes_in_session(
    session,
    *,
    policy_id: str,
    cap_usd: Decimal,
    actor: str,
    reason: str,
) -> int:
    """Fence all current/future template-funded authorities in the policy transaction.

    Scoped overrides are not template-funded. Set-based work avoids an ORM loop
    per account. A concurrent recovery or policy owner aborts the entire edit,
    so a successful policy write cannot leave some funders on the previous cap.
    """
    tenant = get_current_tenant()
    require_tenant(tenant)
    usd_units(cap_usd)
    _operator_text(actor)
    _operator_text(reason)
    params = {
        "tenant": tenant,
        "policy": policy_id,
        "cap": cap_usd,
        "actor": actor,
        "reason": reason,
        "lease": LEASE_SECONDS,
    }
    expected = (
        (
            await session.execute(
                sa.text("""
        SELECT count(*) AS total, count(*) FILTER(WHERE status<>'active') AS unavailable
        FROM funder_authorities WHERE tenant_name=:tenant AND policy_template_id=:policy
            AND NOT has_cap_override AND status<>'retired' AND cap_usd<>:cap
            AND period_start>=date_trunc('month',now() AT TIME ZONE 'UTC')::date
    """),
                params,
            )
        )
        .mappings()
        .one()
    )
    if expected["unavailable"]:
        raise AuthorityUnavailable("A template-funded budget is recovering; retry the policy edit")
    changed = await session.scalar(
        sa.text("""
        WITH targets AS MATERIALIZED (
            SELECT a.*, gen_random_uuid() AS change_id FROM funder_authorities a
            WHERE tenant_name=:tenant AND policy_template_id=:policy AND NOT has_cap_override
                AND status='active' AND cap_usd<>:cap
                AND period_start>=date_trunc('month',now() AT TIME ZONE 'UTC')::date
            ORDER BY subject_key,period_start FOR UPDATE
        ), intents AS (
            INSERT INTO funder_policy_changes(change_id,subject_key,period_start,generation,epoch,
                previous_digest,previous_cap_usd,target_digest,target_cap_usd,actor,reason)
            SELECT change_id,subject_key,period_start,generation,epoch+1,policy_digest,cap_usd,
                encode(sha256(convert_to(change_id::text,'UTF8')),'hex'),:cap,:actor,:reason FROM targets
            RETURNING *
        ), updated AS (
            UPDATE funder_authorities a SET status='rebuilding',epoch=i.epoch,lease_token=i.change_id,
                policy_digest=i.target_digest,cap_usd=i.target_cap_usd,
                lease_until=clock_timestamp()+make_interval(secs=>:lease)
            FROM intents i WHERE a.subject_key=i.subject_key AND a.period_start=i.period_start
            RETURNING a.subject_key
        ) SELECT count(*) FROM updated
    """),
        params,
    )
    if changed != expected["total"]:
        raise AuthorityUnavailable("Template funder ownership changed during the edit; retry")
    return changed


async def prepare_funder_policy_change_in_session(
    session,
    *,
    previous: FunderFence,
    cap_usd: Decimal,
    actor: str,
    reason: str,
) -> uuid.UUID:
    """Call in the SAME transaction as the authorized admin policy edit.

    A fresh transition digest prevents A -> B -> A cap changes from reusing an
    old fence. Epoch advancement also fences delayed privileged rebuild writes.
    No Redis call or financial-total query is made inside this transaction.
    """
    tenant = get_current_tenant()
    require_tenant(tenant)
    _operator_text(actor)
    _operator_text(reason)
    usd_units(cap_usd)
    row = (
        (
            await session.execute(
                sa.text("""
        SELECT * FROM funder_authorities WHERE tenant_name=:tenant AND subject_key=:subject
            AND period_start=:period FOR UPDATE
    """),
                {"tenant": tenant, "subject": previous.subject_key, "period": previous.period_start},
            )
        )
        .mappings()
        .one_or_none()
    )
    if row is None or row["status"] != "active" or fence_from_row(row) != previous:
        raise AuthorityUnavailable("Policy edit requires the current active funder fence")
    change_id = uuid.uuid4()
    digest = canonical_json_digest({"change_id": str(change_id), "cap_usd": str(cap_usd)})
    epoch = row["epoch"] + 1
    params = {
        "id": change_id,
        "subject": previous.subject_key,
        "period": previous.period_start,
        "generation": previous.generation,
        "epoch": epoch,
        "previous": previous.policy_digest,
        "previous_cap": previous.cap_usd,
        "target": digest,
        "cap": cap_usd,
        "actor": actor,
        "reason": reason,
    }
    await session.execute(
        sa.text("""
        INSERT INTO funder_policy_changes(change_id, subject_key, period_start, generation, epoch,
            previous_digest, previous_cap_usd, target_digest, target_cap_usd, actor, reason)
        VALUES(:id,:subject,:period,:generation,:epoch,:previous,:previous_cap,:target,:cap,:actor,:reason)
    """),
        params,
    )
    await session.execute(
        sa.text("""
        UPDATE funder_authorities SET status='rebuilding', epoch=:epoch, lease_token=:id,
            policy_digest=:target, cap_usd=:cap,
            lease_until=clock_timestamp()+make_interval(secs => :lease)
        WHERE subject_key=:subject AND period_start=:period
    """),
        {**params, "lease": LEASE_SECONDS},
    )
    return change_id


async def deliver_funder_policy_change(
    sessions: SessionFactory,
    authority: FunderRedisAuthority,
    *,
    change_id: uuid.UUID,
) -> FunderFence:
    """Retry this exact durable intent after a lost reply; never reset balances."""
    tenant = get_current_tenant()
    require_tenant(tenant)
    async with bounded_session(sessions) as session:
        row = (
            (
                await session.execute(
                    sa.text("""
            SELECT c.*, a.environment, a.shard_key, a.tenant_name, a.epoch AS current_epoch,
                a.generation AS current_generation, a.policy_digest, a.cap_usd, a.status, a.lease_token
            FROM funder_policy_changes c JOIN funder_authorities a USING(subject_key,period_start)
            WHERE c.change_id=:id AND a.tenant_name=:tenant
        """),
                    {"id": change_id, "tenant": tenant},
                )
            )
            .mappings()
            .one_or_none()
        )
    if row is None:
        raise AuthorityUnavailable("Policy change does not belong to the active tenant")
    previous = replace(fence_from_row(row), policy_digest=row["previous_digest"], cap_usd=row["previous_cap_usd"])
    target = replace(previous, policy_digest=row["target_digest"], cap_usd=row["target_cap_usd"])
    if row["applied_at"] is not None:
        return target
    if (row["current_epoch"], row["current_generation"], row["lease_token"], row["status"]) != (
        row["epoch"],
        row["generation"],
        change_id,
        "rebuilding",
    ):
        raise AuthorityUnavailable("Policy change was superseded by another authority owner")
    await authority.update_policy(previous, target, recovery_epoch=row["epoch"])
    async with bounded_session(sessions) as session:
        changed = await session.scalar(
            sa.text("""
            UPDATE funder_authorities SET status='active', policy_digest=:digest, cap_usd=:cap,
                lease_until=clock_timestamp()
            WHERE tenant_name=:tenant AND subject_key=:subject AND period_start=:period
                AND generation=:generation AND epoch=:epoch AND lease_token=:id
            RETURNING generation
        """),
            {
                "tenant": tenant,
                "subject": target.subject_key,
                "period": target.period_start,
                "generation": target.generation,
                "epoch": row["epoch"],
                "id": change_id,
                "digest": target.policy_digest,
                "cap": target.cap_usd,
            },
        )
        if changed is None:
            raise AuthorityUnavailable("Policy change lost authority ownership before certification")
        await session.execute(
            sa.text("""
            UPDATE funder_policy_changes SET applied_at=coalesce(applied_at,now()) WHERE change_id=:id
        """),
            {"id": change_id},
        )
        await session.commit()
    return target


async def deliver_due_policy_changes(sessions: SessionFactory, authority: FunderRedisAuthority) -> dict[str, int]:
    """Finish interrupted admin edits in the financial lane, without provider I/O.

    At most ten intents and twenty seconds per pass. Missing Redis requires a
    fresh privileged rebuild after the old owner expires; this never initializes
    from the new cap or treats missing balances as zero. Each rebuild pass is one
    bounded page, and only this worker's own runs are resumed automatically.
    """
    tenant = get_current_tenant()
    require_tenant(tenant)
    async with bounded_session(sessions) as session:
        rows = (
            (
                await session.execute(
                    sa.text("""
                SELECT a.*, c.change_id, c.epoch AS change_epoch,
                    r.run_id AS resume_run_id, a.lease_until<=clock_timestamp() AS lease_expired
                FROM funder_policy_changes c JOIN funder_authorities a USING(subject_key,period_start)
                LEFT JOIN funder_rebuild_runs r ON r.run_id=a.lease_token AND r.actor=:actor
                WHERE a.tenant_name=:tenant AND c.applied_at IS NULL AND c.next_retry_at<=now()
                    AND a.policy_digest=c.target_digest AND a.cap_usd=c.target_cap_usd
                    AND ((a.status='rebuilding' AND (a.lease_token=c.change_id OR r.run_id IS NOT NULL))
                        OR a.status='active')
                ORDER BY c.next_retry_at,c.change_id LIMIT 10
            """),
                    {"tenant": tenant, "actor": POLICY_RECOVERY_ACTOR},
                )
            )
            .mappings()
            .all()
        )
    results: dict[str, int] = {}
    deadline = time.monotonic() + 20
    for row in rows:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        try:
            async with asyncio.timeout(remaining):
                fence = fence_from_row(row)
                if row["resume_run_id"] is not None:
                    fence = await rebuild_funder(
                        sessions,
                        authority,
                        fence,
                        actor=POLICY_RECOVERY_ACTOR,
                        reason="Resume interrupted cap change recovery",
                        max_pages=1,
                        resume_run_id=None if row["lease_expired"] else row["resume_run_id"],
                    )
                elif row["status"] != "active":
                    try:
                        fence = await deliver_funder_policy_change(sessions, authority, change_id=row["change_id"])
                    except AuthorityUnavailable:
                        if not row["lease_expired"]:
                            raise
                        fence = await rebuild_funder(
                            sessions,
                            authority,
                            fence,
                            actor=POLICY_RECOVERY_ACTOR,
                            reason="Recover interrupted cap change",
                            max_pages=1,
                        )
                await authority.read(fence)
                async with bounded_session(sessions) as session:
                    applied = await session.scalar(
                        sa.text("""
                        UPDATE funder_policy_changes c SET applied_at=coalesce(c.applied_at,now())
                        FROM funder_authorities a WHERE c.change_id=:id
                            AND a.subject_key=c.subject_key AND a.period_start=c.period_start
                            AND a.tenant_name=:tenant AND a.status='active'
                            AND a.policy_digest=c.target_digest AND a.cap_usd=c.target_cap_usd
                        RETURNING c.change_id
                    """),
                        {"id": row["change_id"], "tenant": tenant},
                    )
                    if applied is None:
                        raise AuthorityUnavailable("Policy delivery lost the active target before acknowledgement")
                    await session.commit()
                result = "applied"
        except RebuildPending:
            result = "checkpointed"
        except Exception:
            logger.error(
                "Funder policy delivery unavailable",
                event="budget.funder_policy.delivery_unavailable",
                data={"tenant": tenant, "change_id": str(row["change_id"])},
                exc_info=True,
            )
            result = "unavailable"
        results[result] = results.get(result, 0) + 1
        if result == "unavailable":
            async with bounded_session(sessions) as session:
                await session.execute(
                    sa.text("""
                    UPDATE funder_policy_changes SET next_retry_at=now()+interval '1 minute'
                    WHERE change_id=:id AND applied_at IS NULL
                """),
                    {"id": row["change_id"]},
                )
                await session.commit()
    return results
