"""Explicit privileged treatment of historical uncertainty, never measured spend.

The operator supplies an independently approved exposure amount or explicitly
accepts leaving an inspected unknown call unreserved. Zero ceilings, timeouts
and current catalog prices cannot authorize either decision. The existing fenced
rebuild publishes usable capacity; late actual charges remain fully accountable.
"""

from decimal import Decimal
from typing import Any
import uuid

import sqlalchemy as sa

from framework.budget.funder_authority import AuthorityConflict, AuthorityUnavailable, FunderFence, usd_units
from framework.budget.funder_delivery import SessionFactory, bounded_session
from framework.budget.funder_rebuild import _operator_text, require_recovery_role
from framework.budget.identity import TenantShardIdentity, require_sha256_digest
from framework.budget.policy import exact_usd
from framework.database.connection import get_current_tenant
from framework.logging.enhanced_logger import get_logger
from framework.security.redaction import redact_text


def _target(fence: FunderFence) -> str:
    tenant = get_current_tenant()
    if tenant is None or fence.shard != TenantShardIdentity.from_tenant_database(
        environment=fence.shard.environment, tenant_database=tenant
    ):
        raise AuthorityUnavailable("Historical exposure requires the exact tenant shard")
    return tenant


async def list_historical_blockers(
    sessions: SessionFactory, fence: FunderFence, *, after: uuid.UUID | None = None, limit: int = 100
) -> list[dict[str, Any]]:
    """One bounded read-only keyset query; no prompts or arbitrary evidence emitted."""
    tenant = _target(fence)
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError("Blocker inventory limit must be 1..100")
    async with bounded_session(sessions) as session:
        await session.execute(sa.text("SET TRANSACTION READ ONLY"))
        rows = (
            (
                await session.execute(
                    sa.text("""
            SELECT p.attempt_id, p.phase, p.created_at, p.evidence_digest, p.reserved_ceiling_usd,
                p.provider, p.model_name
            FROM provider_attempt_evidence p
            JOIN funder_authorities a ON a.subject_key=:subject AND a.period_start=:period
                AND a.tenant_name=:tenant AND a.environment=:environment AND a.shard_key=:shard
            WHERE p.tenant_name=:tenant
                AND (p.budget_subject_key=:subject OR (a.include_unscoped AND p.budget_subject_key IS NULL))
                AND coalesce(p.budget_period_start,date_trunc('month',p.created_at AT TIME ZONE 'UTC')::date)=:period
                AND (p.phase IN ('dispatchable','unknown') OR (p.phase='settled' AND NOT EXISTS(
                    SELECT 1 FROM llm_usage_events u WHERE u.provider_attempt_id=p.attempt_id)))
                AND NOT EXISTS(SELECT 1 FROM funder_attempt_bindings b WHERE b.attempt_id=p.attempt_id)
                AND NOT EXISTS(SELECT 1 FROM legacy_attempt_cutoff c WHERE c.attempt_id=p.attempt_id)
                AND NOT EXISTS(SELECT 1 FROM historical_exposure_holds h WHERE h.attempt_id=p.attempt_id
                    AND h.subject_key=:subject AND h.period_start=:period AND h.evidence_digest=p.evidence_digest)
                AND NOT EXISTS(SELECT 1 FROM historical_exposure_exclusions x WHERE x.attempt_id=p.attempt_id
                    AND x.tenant_name=:tenant AND x.environment=:environment AND x.subject_key=:subject
                    AND x.period_start=:period AND x.evidence_digest=p.evidence_digest)
                AND (CAST(:after AS uuid) IS NULL OR p.attempt_id>CAST(:after AS uuid))
            ORDER BY p.attempt_id LIMIT :limit
        """),
                    {
                        "tenant": tenant,
                        "subject": fence.subject_key,
                        "period": fence.period_start,
                        "environment": fence.shard.environment,
                        "shard": fence.shard.tenant_shard_key,
                        "after": after,
                        "limit": limit,
                    },
                )
            )
            .mappings()
            .all()
        )
    return [
        {
            **dict(row),
            "attempt_id": str(row["attempt_id"]),
            "created_at": row["created_at"].isoformat(),
            "reserved_ceiling_usd": str(row["reserved_ceiling_usd"]),
        }
        for row in rows
    ]


async def _retain_historical_treatment(
    sessions: SessionFactory,
    fence: FunderFence,
    *,
    attempt_id: uuid.UUID,
    expected_evidence_digest: str,
    exposure_usd: Decimal | None,
    actor: str,
    reason: str,
    approval_reference: str,
    excluded: bool = False,
) -> str:
    tenant = _target(fence)
    if type(attempt_id) is not uuid.UUID:
        raise ValueError("Attempt identity must be a UUID")
    require_sha256_digest(expected_evidence_digest, field_name="attempt evidence")
    for value in (actor, reason, approval_reference):
        _operator_text(value)
        if len(value) > 512:
            raise ValueError("Operator audit fields must not exceed 512 characters")
    if not excluded and (type(exposure_usd) is not Decimal or not exposure_usd.is_finite() or exposure_usd <= 0):
        raise ValueError("Approved exposure must be a positive finite exact Decimal")
    if exposure_usd is not None and exact_usd(exposure_usd) != exposure_usd:
        raise ValueError("Approved exposure exceeds counter precision")
    if exposure_usd is not None:
        usd_units(exposure_usd)
    conflict_query = (
        "SELECT EXISTS(SELECT 1 FROM historical_exposure_holds WHERE attempt_id=:attempt)"
        if excluded
        else "SELECT EXISTS(SELECT 1 FROM historical_exposure_exclusions WHERE attempt_id=:attempt)"
    )
    existing_query = (
        "SELECT * FROM historical_exposure_exclusions WHERE attempt_id=:attempt"
        if excluded
        else "SELECT * FROM historical_exposure_holds WHERE attempt_id=:attempt"
    )
    params = {
        "attempt": attempt_id,
        "tenant": tenant,
        "environment": fence.shard.environment,
        "subject": fence.subject_key,
        "period": fence.period_start,
        "generation": fence.generation,
        "digest": expected_evidence_digest,
        "amount": exposure_usd,
        "actor": actor,
        "reason": reason,
        "approval": approval_reference,
    }
    async with bounded_session(sessions) as session:
        await require_recovery_role(session)
        # Same attempt -> authority order as a late receipt. No Redis calls or
        # provider I/O occur inside this transaction.
        attempt = (
            (
                await session.execute(
                    sa.text(
                        "SELECT evidence_digest FROM provider_attempt_evidence WHERE attempt_id=:attempt FOR UPDATE"
                    ),
                    params,
                )
            )
            .mappings()
            .one_or_none()
        )
        if attempt is None or attempt["evidence_digest"] != expected_evidence_digest:
            raise AuthorityConflict("Historical attempt evidence changed or is absent")
        if await session.scalar(sa.text(conflict_query), params):
            raise AuthorityConflict("Historical attempt already has a different exposure treatment")
        existing = (await session.execute(sa.text(existing_query), params)).mappings().one_or_none()
        if existing is not None:
            expected = {
                "tenant_name": tenant,
                "environment": params["environment"],
                "subject_key": fence.subject_key,
                "period_start": fence.period_start,
                "generation": fence.generation,
                "evidence_digest": expected_evidence_digest,
                "actor": actor,
                "reason": reason,
                "approval_reference": approval_reference,
            }
            if not excluded:
                expected["exposure_usd"] = exposure_usd
            if any(existing[key] != value for key, value in expected.items()):
                raise AuthorityConflict("Historical attempt already has a different exposure approval")
            return "existing"
        row = (
            (
                await session.execute(
                    sa.text(
                        "SELECT generation,policy_digest,cap_usd,environment,shard_key "
                        "FROM funder_authorities WHERE subject_key=:subject AND period_start=:period "
                        "AND tenant_name=:tenant FOR UPDATE"
                    ),
                    params,
                )
            )
            .mappings()
            .one_or_none()
        )
        if row is None or (
            row["generation"],
            row["policy_digest"],
            row["cap_usd"],
            row["environment"],
            row["shard_key"],
        ) != (
            fence.generation,
            fence.policy_digest,
            fence.cap_usd,
            fence.shard.environment,
            fence.shard.tenant_shard_key,
        ):
            raise AuthorityUnavailable("Historical exposure authority changed after inspection")
        if excluded:
            await session.execute(
                sa.text("""INSERT INTO historical_exposure_exclusions(attempt_id,tenant_name,
                environment,subject_key,period_start,generation,evidence_digest,actor,reason,approval_reference)
                VALUES(:attempt,:tenant,:environment,:subject,:period,:generation,:digest,:actor,:reason,:approval)"""),
                params,
            )
        else:
            await session.execute(
                sa.text("""INSERT INTO historical_exposure_holds(attempt_id,tenant_name,environment,
            subject_key,period_start,generation,evidence_digest,exposure_usd,actor,reason,approval_reference)
            VALUES(:attempt,:tenant,:environment,:subject,:period,:generation,:digest,:amount,:actor,:reason,:approval)
        """),
                params,
            )
        await session.commit()
    get_logger().info(
        "Historical provider exposure treatment recorded; fenced recovery is required",
        event="historical_provider_exposure_excluded" if excluded else "historical_provider_exposure_retained",
        data={
            "tenant": tenant,
            "environment": fence.shard.environment,
            "subject": fence.subject_key,
            "period": fence.period_start.isoformat(),
            "attempt_id": str(attempt_id),
            **({"exposure_usd": str(exposure_usd)} if not excluded else {"uncertain_exposure_unreserved": True}),
            "actor": redact_text(actor, max_chars=512),
        },
    )
    return "applied"


async def hold_historical_exposure(
    sessions: SessionFactory,
    fence: FunderFence,
    *,
    attempt_id: uuid.UUID,
    expected_evidence_digest: str,
    exposure_usd: Decimal,
    actor: str,
    reason: str,
    approval_reference: str,
) -> str:
    return await _retain_historical_treatment(
        sessions,
        fence,
        attempt_id=attempt_id,
        expected_evidence_digest=expected_evidence_digest,
        exposure_usd=exposure_usd,
        actor=actor,
        reason=reason,
        approval_reference=approval_reference,
    )


async def exclude_historical_exposure(
    sessions: SessionFactory,
    fence: FunderFence,
    *,
    attempt_id: uuid.UUID,
    expected_evidence_digest: str,
    actor: str,
    reason: str,
    approval_reference: str,
) -> str:
    """Explicit acceptance of unreserved historical uncertainty; never a measured zero charge."""
    return await _retain_historical_treatment(
        sessions,
        fence,
        attempt_id=attempt_id,
        expected_evidence_digest=expected_evidence_digest,
        exposure_usd=None,
        actor=actor,
        reason=reason,
        approval_reference=approval_reference,
        excluded=True,
    )
