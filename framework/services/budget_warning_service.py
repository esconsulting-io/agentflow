"""Monthly budget warning calculation and viewer-scoped delivery claims."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Literal, cast

from sqlalchemy import select
from sqlalchemy.dialects import postgresql

from framework.database.base import AGENT_TEXT_PART_TYPE
from framework.database.connection import get_database, tenant_context
from framework.database.migration_models import BudgetWarningDelivery
from framework.logging.enhanced_logger import get_logger

logger = get_logger()

BUDGET_WARNING_THRESHOLD_PERCENT = 5.0
BudgetWarningScope = Literal["user", "tenant"]


@dataclass(frozen=True)
class BudgetWarningSnapshot:
    period_start: datetime
    period_resets_at: datetime
    tenant_remaining_percent: float | None
    user_remaining_percent: float | None


@dataclass(frozen=True)
class BudgetWarningPreflight:
    period_start: datetime
    tenant_remaining_percent: float | None
    user_remaining_percent: float | None


def _month_start(now: datetime) -> datetime:
    current = now.astimezone(timezone.utc)
    return datetime(current.year, current.month, 1, tzinfo=timezone.utc)


def _remaining_percent(cap: Decimal, spend: Decimal) -> float | None:
    if cap <= 0:
        return None
    return float(max(Decimal(0), (cap - max(spend, Decimal(0))) / cap * 100))


def _display_percent(remaining_percent: float) -> float:
    """Keep tiny positive balances visible instead of rendering as 0.0%."""
    return max(0.1, round(remaining_percent, 1))


def _in_warning_band(remaining_percent: float | None) -> bool:
    return remaining_percent is not None and 0 < remaining_percent <= BUDGET_WARNING_THRESHOLD_PERCENT


async def _read_snapshot(tenant_id: str, user_id: str) -> BudgetWarningSnapshot:
    # These helpers are the same reads used by enforcement. Import lazily to
    # avoid the service cycle created by the LLM service's config lookups.
    from framework.llm.litellm_service import (
        _recorded_monthly_usage_spends,
        _tenant_budget_cap,
        _user_budget_cap,
        next_month_reset_utc,
    )

    now = datetime.now(timezone.utc)
    tenant_spend, user_spend = await _recorded_monthly_usage_spends(tenant_id, user_id)
    tenant_cap, user_cap = await asyncio.gather(
        _tenant_budget_cap(tenant_id),
        _user_budget_cap(tenant_id, user_id),
    )
    return BudgetWarningSnapshot(
        period_start=_month_start(now),
        period_resets_at=next_month_reset_utc(now),
        tenant_remaining_percent=_remaining_percent(tenant_cap, tenant_spend),
        user_remaining_percent=_remaining_percent(user_cap, user_spend),
    )


async def capture_preflight(tenant_id: str, user_id: str) -> BudgetWarningPreflight | None:
    """Capture the pre-turn budget state without blocking the chat on failure."""
    try:
        snapshot = await _read_snapshot(tenant_id, user_id)
    except Exception as exc:  # noqa: BLE001 - warnings must never block a turn
        logger.warning(
            f"Budget warning preflight unavailable for tenant={tenant_id}: {exc}",
            event="budget_warning.preflight_failed",
        )
        return None
    return BudgetWarningPreflight(
        period_start=snapshot.period_start,
        tenant_remaining_percent=snapshot.tenant_remaining_percent,
        user_remaining_percent=snapshot.user_remaining_percent,
    )


async def _claim_delivery(
    *,
    user_id: str,
    conversation_id: str,
    assistant_part_id: str,
    root_call_id: str,
    scope: BudgetWarningScope,
    period_start: datetime,
    remaining_percent: float,
    period_resets_at: datetime,
) -> dict[str, Any] | None:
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
    async with db.async_session_factory() as session, session.begin():
        result = await session.execute(statement)
        if result.rowcount != 1:
            return None
    return {
        "scope": scope,
        "remaining_percent": _display_percent(remaining_percent),
        "period": "month",
        "period_resets_at": period_resets_at.isoformat(),
        "action_id": "cost_budget",
    }


async def _assistant_part_id(conversation_id: str, root_call_id: str) -> str | None:
    from framework.services.conversation_service import ConversationService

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
) -> dict[str, Any] | None:
    """Claim at most one warning and return its viewer-safe wire payload."""
    if preflight is None:
        return None
    try:
        snapshot = await _read_snapshot(tenant_id, user_id)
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
            assistant_part_id = await _assistant_part_id(conversation_id, root_call_id)
            if assistant_part_id is None:
                return None
            for remaining_percent, scope in candidates:
                warning = await _claim_delivery(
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
            f"Budget warning projection failed for conversation={conversation_id}: {exc}",
            event="budget_warning.projection_failed",
        )
        return None


def _delivery_payload(row: BudgetWarningDelivery) -> dict[str, Any]:
    return {
        "scope": row.scope,
        "remaining_percent": float(row.remaining_percent),
        "period": "month",
        "period_resets_at": row.period_resets_at.isoformat(),
        "action_id": "cost_budget",
    }


async def list_for_viewer(conversation_id: str, user_id: str) -> dict[str, dict[str, Any]]:
    try:
        db = await get_database()
        statement = select(BudgetWarningDelivery).where(
            BudgetWarningDelivery.conversation_id == conversation_id,
            BudgetWarningDelivery.user_id == user_id,
        )
        async with db.async_session_factory() as session:
            rows = list((await session.execute(statement)).scalars())
        return {cast(str, row.assistant_part_id): _delivery_payload(row) for row in rows}
    except Exception as exc:  # noqa: BLE001 - missing warning state must not hide the conversation
        logger.warning(
            f"Budget warning delivery lookup failed for conversation={conversation_id}: {exc}",
            event="budget_warning.delivery_lookup_failed",
        )
        return {}


async def get_for_turn(conversation_id: str, user_id: str, root_call_id: str) -> dict[str, Any] | None:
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
        async with db.async_session_factory() as session:
            row = (await session.execute(statement)).scalar_one_or_none()
        return _delivery_payload(row) if row is not None else None
    except Exception as exc:  # noqa: BLE001 - recovery remains available without optional warning state
        logger.warning(
            f"Budget warning turn lookup failed for conversation={conversation_id}: {exc}",
            event="budget_warning.turn_lookup_failed",
        )
        return None
