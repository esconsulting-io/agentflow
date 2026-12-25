"""Monthly budget warning calculation and viewer-scoped delivery claims."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, Literal, TypedDict, cast

from sqlalchemy import select
from sqlalchemy.dialects import postgresql
from sqlalchemy.engine import CursorResult

from agentflow_core.budget.attempt_funding import AttemptFundingEvidence
from agentflow_core.budget.funder_admission import AdmissionLimit, read_admission_headroom
from agentflow_core.budget.funder_runtime import runtime_authority
from agentflow_core.budget.partitions import next_month_reset_utc
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.database.base import AGENT_TEXT_PART_TYPE
from agentflow_core.database.connection import get_async_session, get_database, tenant_context
from agentflow_core.database.migration_models import BudgetWarningDelivery
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.security.redaction import exception_log_data
from agentflow_core.utils.db_session import session_scope, write_scope

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession


logger = get_logger()

BUDGET_WARNING_THRESHOLD_PERCENT = 5.0
BudgetWarningScope = Literal["user", "tenant"]


class BudgetWarningPayload(TypedDict):
    """The viewer-safe wire payload of one delivered budget warning."""

    scope: BudgetWarningScope
    remaining_percent: float
    period: Literal["month"]
    period_resets_at: str
    action_id: Literal["cost_budget"]


@dataclass(frozen=True)
class BudgetWarningSnapshot:
    period_start: datetime
    period_resets_at: datetime
    tenant_remaining_percent: float | None
    user_remaining_percent: float | None


@dataclass(frozen=True)
class BudgetWarningPreflight:
    funding: AttemptFundingEvidence
    period_start: datetime
    tenant_remaining_percent: float | None
    user_remaining_percent: float | None


def _month_start(now: datetime) -> datetime:
    current = now.astimezone(timezone.utc)
    return datetime(current.year, current.month, 1, tzinfo=timezone.utc)


def _remaining_percent(limit: AdmissionLimit | None) -> float | None:
    if limit is None or limit.cap_usd <= 0:
        return None
    return float(limit.remaining_usd / limit.cap_usd * 100)


def _display_percent(remaining_percent: float) -> float:
    """Keep tiny positive balances visible instead of rendering as 0.0%."""
    return max(0.1, round(remaining_percent, 1))


def _in_warning_band(remaining_percent: float | None) -> bool:
    return remaining_percent is not None and 0 < remaining_percent <= BUDGET_WARNING_THRESHOLD_PERCENT


async def read_snapshot(funding: AttemptFundingEvidence) -> BudgetWarningSnapshot:
    now = datetime.now(timezone.utc)
    async with tenant_context(funding.tenant_id):
        headroom = await read_admission_headroom(
            get_async_session, runtime_authority(), funding=funding.model_copy(update={"captured_at": now})
        )
    return BudgetWarningSnapshot(
        period_start=_month_start(now),
        period_resets_at=next_month_reset_utc(now),
        tenant_remaining_percent=_remaining_percent(headroom.funder),
        user_remaining_percent=_remaining_percent(headroom.user),
    )


async def capture_preflight(principal: AuthenticatedPrincipal) -> BudgetWarningPreflight | None:
    """Capture the pre-turn budget state without blocking the chat on failure."""
    try:
        funding = AttemptFundingEvidence(
            tenant_id=principal.tenant_name,
            user_id=principal.user_id,
            principal_type=principal.principal_kind,
            context=principal.runtime_budget_context,
            captured_at=datetime.now(timezone.utc),
        )
        snapshot = await read_snapshot(funding)
    except Exception as exc:  # noqa: BLE001 - warnings must never block a turn
        logger.warning(
            "Budget warning preflight unavailable",
            event="budget_warning.preflight_failed",
            data={"tenant": principal.tenant_name, **exception_log_data(exc)},
            exc_info=True,
        )
        return None
    return BudgetWarningPreflight(
        funding=funding,
        period_start=snapshot.period_start,
        tenant_remaining_percent=snapshot.tenant_remaining_percent,
        user_remaining_percent=snapshot.user_remaining_percent,
    )


async def claim_delivery(
    *,
    user_id: str,
    conversation_id: str,
    assistant_part_id: str,
    root_call_id: str,
    scope: BudgetWarningScope,
    period_start: datetime,
    remaining_percent: float,
    period_resets_at: datetime,
    session: AsyncSession | None = None,
) -> BudgetWarningPayload | None:
    db = await get_database()
    statement = (
        postgresql.insert(BudgetWarningDelivery)
        .values(
            user_id=user_id,
            conversation_id=conversation_id,
            assistant_part_id=assistant_part_id,
            root_call_id=root_call_id,
            scope=scope,
            period_start=period_start,
            remaining_percent=_display_percent(remaining_percent),
            period_resets_at=period_resets_at,
        )
        .on_conflict_do_nothing(index_elements=["user_id", "scope", "period_start"])
    )
    async with write_scope(db, session) as session:
        result = await session.execute(statement)
        if cast(CursorResult[Any], result).rowcount != 1:  # stub: AsyncSession.execute drops CursorResult
            return None
    return {
        "scope": scope,
        "remaining_percent": _display_percent(remaining_percent),
        "period": "month",
        "period_resets_at": period_resets_at.isoformat(),
        "action_id": "cost_budget",
    }


async def find_assistant_part_id(conversation_id: str, root_call_id: str) -> str | None:
    parts = await ConversationService.get_conversation_parts(
        conversation_id,
        part_type=AGENT_TEXT_PART_TYPE,
        root_call_id=root_call_id,
    )
    assistant_parts = [
        part
        for part in sorted(parts, key=lambda part: part.seq)
        if part.part_type == AGENT_TEXT_PART_TYPE and part.call_id == root_call_id and part.content
    ]
    return assistant_parts[-1].id if assistant_parts else None


async def project_completed_turn(
    *,
    tenant_id: str,
    user_id: str,
    conversation_id: str,
    root_call_id: str,
    preflight: BudgetWarningPreflight | None,
) -> BudgetWarningPayload | None:
    """Claim at most one warning and return its viewer-safe wire payload."""
    if preflight is None:
        return None
    try:
        if preflight.funding.tenant_id != tenant_id or preflight.funding.user_id != user_id:
            raise ValueError("Budget warning principal changed after preflight")
        snapshot = await read_snapshot(preflight.funding)
        tenant_in_band = _in_warning_band(snapshot.tenant_remaining_percent)
        user_crossed = (
            snapshot.period_start == preflight.period_start
            and preflight.user_remaining_percent is not None
            and preflight.user_remaining_percent > BUDGET_WARNING_THRESHOLD_PERCENT
            and _in_warning_band(snapshot.user_remaining_percent)
        )
        if not tenant_in_band and not user_crossed:
            return None

        candidates: list[tuple[float, BudgetWarningScope]] = []
        if user_crossed and snapshot.user_remaining_percent is not None:
            candidates.append((snapshot.user_remaining_percent, "user"))
        if tenant_in_band and snapshot.tenant_remaining_percent is not None:
            candidates.append((snapshot.tenant_remaining_percent, "tenant"))
        # Lower remaining balance wins. Equal balances prefer the personal
        # warning because it is the narrower scope and more actionable.
        candidates.sort(key=lambda candidate: (candidate[0], 0 if candidate[1] == "user" else 1))
        async with tenant_context(tenant_id):
            assistant_part_id = await find_assistant_part_id(conversation_id, root_call_id)
            if assistant_part_id is None:
                return None
            for remaining_percent, scope in candidates:
                warning = await claim_delivery(
                    user_id=user_id,
                    conversation_id=conversation_id,
                    assistant_part_id=assistant_part_id,
                    root_call_id=root_call_id,
                    scope=scope,
                    period_start=snapshot.period_start,
                    remaining_percent=remaining_percent,
                    period_resets_at=snapshot.period_resets_at,
                )
                if warning is not None:
                    return warning
        return None
    except Exception as exc:  # noqa: BLE001 - warnings must never fail a completed turn
        logger.warning(
            "Budget warning projection failed",
            event="budget_warning.projection_failed",
            data={"conversation_id": conversation_id, **exception_log_data(exc)},
            exc_info=True,
        )
        return None


def _delivery_scope(scope: str) -> BudgetWarningScope:
    if scope == "user" or scope == "tenant":
        return scope
    raise ValueError(f"Unknown budget warning scope {scope!r}")


def _delivery_payload(row: BudgetWarningDelivery) -> BudgetWarningPayload:
    return {
        "scope": _delivery_scope(row.scope),
        "remaining_percent": float(row.remaining_percent),
        "period": "month",
        "period_resets_at": row.period_resets_at.isoformat(),
        "action_id": "cost_budget",
    }


async def list_for_viewer(
    conversation_id: str, user_id: str, *, session: AsyncSession | None = None
) -> dict[str, BudgetWarningPayload]:
    try:
        db = await get_database()
        statement = select(BudgetWarningDelivery).where(
            BudgetWarningDelivery.conversation_id == conversation_id,
            BudgetWarningDelivery.user_id == user_id,
        )
        async with session_scope(db, session) as read_session:
            rows = list((await read_session.execute(statement)).scalars())
        return {cast(str, row.assistant_part_id): _delivery_payload(row) for row in rows}
    except Exception as exc:  # noqa: BLE001 - missing warning state must not hide the conversation
        logger.warning(
            "Budget warning delivery lookup failed",
            event="budget_warning.delivery_lookup_failed",
            data={"conversation_id": conversation_id, **exception_log_data(exc)},
            exc_info=True,
        )
        return {}


async def get_for_turn(
    conversation_id: str, user_id: str, root_call_id: str, *, session: AsyncSession | None = None
) -> BudgetWarningPayload | None:
    try:
        db = await get_database()
        statement = (
            select(BudgetWarningDelivery)
            .where(
                BudgetWarningDelivery.conversation_id == conversation_id,
                BudgetWarningDelivery.user_id == user_id,
                BudgetWarningDelivery.root_call_id == root_call_id,
            )
            .order_by(BudgetWarningDelivery.created_at.desc())
            .limit(1)
        )
        async with session_scope(db, session) as read_session:
            row = (await read_session.execute(statement)).scalar_one_or_none()
        return _delivery_payload(row) if row is not None else None
    except Exception as exc:  # noqa: BLE001 - recovery remains available without optional warning state
        logger.warning(
            "Budget warning turn lookup failed",
            event="budget_warning.turn_lookup_failed",
            data={"conversation_id": conversation_id, **exception_log_data(exc)},
            exc_info=True,
        )
        return None
