"""Read-only monthly admission diagnostics, distinct from financial reporting."""

from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
import json

import sqlalchemy as sa

from agentflow_core.budget.active_policy import get_active_budget_policy_in_session
from agentflow_core.budget.effective_policy import resolve_effective_budget_policy
from agentflow_core.budget.funder_admission import AdmissionLimit
from agentflow_core.budget.funder_authority import AuthorityUnavailable, FunderState
from agentflow_core.budget.funder_delivery import SessionFactory, bounded_session, require_tenant
from agentflow_core.budget.funder_runtime import load_runtime_fence, runtime_authority
from agentflow_core.budget.user_admission import user_caps_in_session
from agentflow_core.budget.user_redis import UserCounter, UserRedisCounter
from agentflow_core.plugins.budget_context import BudgetContext
from agentflow_core.plugins.budget_principals import BOT_PRINCIPAL_SQL_PATTERNS, has_individual_budget
from agentflow_core.usage_contracts.canonical_json import canonical_json_digest
from agentflow_core.utils.principal_ref import PrincipalKind, parse_canonical_principal_id
from agentflow_core.utils.validation import is_exact_str


@dataclass(frozen=True)
class HumanAdmissionDiagnostic:
    user_id: str
    settled: Decimal
    reserved: Decimal
    cap: Decimal | None


@dataclass(frozen=True)
class AdmissionDiagnostics:
    scope_key: str
    observed_at: datetime
    funder: FunderState
    policy_id: str
    policy_version: int
    user_budget_enabled: bool
    projection_revision: str
    principals: list[HumanAdmissionDiagnostic]
    next_cursor: str | None


# Only roster identities come from accounting history. Admission amounts never do.
_ROSTER = """
    SELECT user_id FROM (
        SELECT evidence #>> '{dispatch_evidence,funding,user_id}' AS user_id
        FROM provider_attempt_evidence
        WHERE tenant_name=:tenant
          AND coalesce(budget_period_start, date_trunc('month',created_at AT TIME ZONE 'UTC')::date)=:period
          AND (evidence #>> '{dispatch_evidence,funding,principal_type}'='human'
               OR (evidence #>> '{dispatch_evidence,funding,principal_type}'='service'
                   AND evidence #>> '{dispatch_evidence,funding,user_id}' LIKE ANY(CAST(:bot_patterns AS text[]))))
        UNION
        SELECT user_id FROM llm_usage_events
        WHERE tenant_name=:tenant AND user_id IS NOT NULL AND (principal_type='human' OR principal_type IS NULL
               OR (principal_type='service' AND user_id LIKE ANY(CAST(:bot_patterns AS text[]))))
          AND coalesce(budget_period_start,date_trunc('month',created_at AT TIME ZONE 'UTC')::date)=:period
        UNION
        SELECT user_id FROM user_budget_config
    ) roster WHERE user_id IS NULL OR user_id='' OR user_id COLLATE "C" > :after
    ORDER BY user_id COLLATE "C" LIMIT :limit
"""


def diagnostic_user_kind(user_id: str) -> PrincipalKind:
    """Preserve legacy human keys; reserved canonical identities retain their verified kind."""
    if not is_exact_str(user_id):
        raise ValueError("Diagnostic user IDs must be exact nonempty identities")
    return parse_canonical_principal_id(user_id).kind if user_id.startswith("afp:") else "human"


async def read_admission_diagnostics(
    sessions: SessionFactory,
    *,
    tenant: str,
    context: BudgetContext,
    limit: int = 500,
    cursor: str | None = None,
    user_ids: list[str] | None = None,
) -> AdmissionDiagnostics:
    """Sequential page observation; ordinary exposure changes do not invalidate a roster cursor."""
    require_tenant(tenant)
    now = datetime.now(timezone.utc)
    fence = await load_runtime_fence(sessions, context=context, instant=now)
    authority = runtime_authority()
    funder = await authority.read(fence)
    async with bounded_session(sessions) as session:
        policy = await get_active_budget_policy_in_session(session, policy_id=context.policy_template_id)
        effective = resolve_effective_budget_policy(budget_context=context, active_template=policy)
        if effective.document.monthly_cap_usd != fence.cap_usd:
            raise AuthorityUnavailable("Saved policy is awaiting admission synchronization")
        guard = canonical_json_digest(
            {
                "tenant": tenant,
                "environment": fence.shard.environment,
                "shard": fence.shard.tenant_shard_key,
                "subject": fence.subject_key,
                "period": str(fence.period_start),
                "generation": str(fence.generation),
                "policy": fence.policy_digest,
                "version": policy.version,
            }
        )
        after = ""
        next_cursor = None
        if cursor is not None:
            try:
                saved = json.loads(cursor)
            except (ValueError, TypeError) as exc:
                raise ValueError("Invalid admission roster cursor") from exc
            if not isinstance(saved, dict) or set(saved) != {"guard", "after"} or saved["guard"] != guard:
                raise ValueError("Admission roster scope or policy changed; reload the first page")
            after = saved["after"]
            diagnostic_user_kind(after)
        if user_ids is not None:
            if cursor is not None:
                raise ValueError("Requested user batches do not use roster cursors")
            if any(not has_individual_budget(diagnostic_user_kind(user_id), user_id) for user_id in user_ids):
                raise ValueError("Human admission diagnostics require human identities")
            ids = list(dict.fromkeys(user_ids))
        else:
            raw_ids = await session.scalars(
                sa.text(_ROSTER),
                {
                    "tenant": tenant,
                    "period": fence.period_start,
                    "after": after,
                    "limit": limit + 1,
                    "bot_patterns": BOT_PRINCIPAL_SQL_PATTERNS,
                },
            )
            try:
                scanned = [(value, diagnostic_user_kind(value)) for value in raw_ids]
            except ValueError as exc:
                raise AuthorityUnavailable("Human admission roster contains an invalid persisted identity") from exc
            has_more = len(scanned) > limit
            scanned = scanned[:limit]
            ids = [value for value, kind in scanned if has_individual_budget(kind, value)]
            if has_more:
                next_cursor = json.dumps({"guard": guard, "after": scanned[-1][0]}, separators=(",", ":"))
        if len(ids) > 500 or not 1 <= limit <= 500:
            raise ValueError("Admission diagnostic pages are limited to 500 users")
        caps = await user_caps_in_session(session, policy=policy, user_ids=ids)
    counter = UserCounter(fence.shard, fence.period_start, "diagnostics")
    revision, balances = await UserRedisCounter(authority.redis).read_many(
        counter, [UserCounter(fence.shard, fence.period_start, user_id).member_key for user_id in ids]
    )
    return AdmissionDiagnostics(
        scope_key=guard,
        observed_at=now,
        funder=funder,
        policy_id=policy.policy_id,
        policy_version=policy.version,
        user_budget_enabled=policy.document.user_budget_enabled,
        projection_revision=revision,
        principals=[
            HumanAdmissionDiagnostic(user_id, settled, reserved, caps[user_id])
            for user_id, (settled, reserved) in zip(ids, balances, strict=True)
        ],
        next_cursor=next_cursor,
    )


def human_remaining(row: HumanAdmissionDiagnostic) -> Decimal | None:
    return AdmissionLimit(row.cap, row.settled, row.reserved).remaining_usd if row.cap is not None else None
