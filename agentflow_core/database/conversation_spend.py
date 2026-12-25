"""Settled spend and unresolved provider exposure per conversation, read from the durable ledger.

Every provider dispatch arms a ``provider_attempt_evidence`` row that records the
conversation it ran for. A charge is known only once its attempt is ``settled``
AND its exact usage row has landed in ``llm_usage_events`` (plus any append-only
adjustments). ``rejected`` attempts provably charged nothing. Every other attempt
(``pre_dispatch``, ``dispatchable``, ``unknown``, or settled but not yet
delivered) may have moved money: it is unresolved and keeps its admission hold.
Estimated ceilings are never settled spend, so they only ever appear as holds.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

import sqlalchemy as sa
from sqlalchemy import Select, func, select

from agentflow_core.database.migration_models import LLMUsageAdjustment, LLMUsageEvent, provider_attempt_evidence

# Must stay textually identical to provider_attempt_conversation_idx and provider_attempt_conversation_stats.
_ATTEMPT_CONVERSATION_ID = provider_attempt_evidence.c.evidence.op("#>>")(
    sa.literal_column("'{dispatch_evidence,conversation_id}'")
)
_UNRESOLVED_PHASES = ("pre_dispatch", "dispatchable", "unknown")


def conversation_spend_select(conversation_ids: Sequence[str] | Select[Any]) -> Select[Any]:
    """One row per conversation: attempts, unresolved attempts, settled USD, held USD, and recorded tokens.

    Token sums read the same usage rows as ``settled_usd``, so, like it, they are
    exact only when ``unresolved_attempts`` is zero.

    ``conversation_ids`` may be a list or a subquery, so callers can embed this
    in a larger statement (evaluation reports, per-run caps) without another round trip.
    """
    attempt = provider_attempt_evidence.c
    adjustments = (
        select(func.sum(LLMUsageAdjustment.amount_usd))
        .where(LLMUsageAdjustment.usage_event_id == LLMUsageEvent.id)
        .scalar_subquery()
    )
    settled_charge = LLMUsageEvent.total_cost_usd + func.coalesce(adjustments, 0)
    unresolved = sa.or_(
        attempt.phase.in_(_UNRESOLVED_PHASES),
        sa.and_(attempt.phase == "settled", LLMUsageEvent.id.is_(None)),
    )
    return (
        select(
            _ATTEMPT_CONVERSATION_ID.label("conversation_id"),
            func.count().label("attempts"),
            func.count().filter(unresolved).label("unresolved_attempts"),
            func.coalesce(func.sum(settled_charge).filter(attempt.phase == "settled"), 0).label("settled_usd"),
            func.coalesce(
                func.sum(attempt.reserved_ceiling_usd).filter(attempt.phase.in_(_UNRESOLVED_PHASES)), 0
            ).label("held_usd"),
            *(
                func.coalesce(func.sum(column), 0).label(column.key)
                for column in (
                    LLMUsageEvent.input_tokens,
                    LLMUsageEvent.output_tokens,
                    LLMUsageEvent.cached_tokens,
                    LLMUsageEvent.reasoning_tokens,
                )
            ),
        )
        .select_from(provider_attempt_evidence)
        .outerjoin(LLMUsageEvent, LLMUsageEvent.provider_attempt_id == attempt.attempt_id)
        .where(_ATTEMPT_CONVERSATION_ID.in_(conversation_ids))
        .group_by(_ATTEMPT_CONVERSATION_ID)
    )


__all__ = ["conversation_spend_select"]
