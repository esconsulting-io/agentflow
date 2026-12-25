"""Persistence of callback delivery identity and processing status for one Slack bot."""

from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from agentflow_core.database.migration_models import SlackEventReceipt
from agentflow_core.utils.datetime_utils import utc_now_aware
from agentflow_core.utils.json_types import JsonObject

_STATUSES = {"received", "processing", "processed", "failed", "ignored"}


def validate_processing_status(status: str) -> None:
    if status not in _STATUSES:
        raise ValueError(f"Unsupported Slack event processing_status: {status}")


async def claim_receipt(
    session: AsyncSession, *, bot_id: UUID, team_id: str, event_id: str, event_type: str | None, payload: JsonObject
) -> tuple[SlackEventReceipt, bool]:
    identity = {"bot_id": bot_id, "slack_team_id": team_id, "slack_event_id": event_id}
    created = await session.scalar(
        insert(SlackEventReceipt)
        .values(**identity, slack_event_type=event_type, payload=payload)
        .on_conflict_do_nothing(index_elements=list(identity))
        .returning(SlackEventReceipt)
    )
    if created is not None:
        return created, True
    # Under READ COMMITTED the winning transaction is visible to the next statement.
    known = await session.execute(sa.select(SlackEventReceipt).filter_by(**identity))
    return known.scalar_one(), False


async def mark_receipt(
    session: AsyncSession, *, bot_id: UUID, team_id: str, event_id: str, status: str, error_info: JsonObject | None
) -> SlackEventReceipt | None:
    now = utc_now_aware()
    return await session.scalar(
        sa.update(SlackEventReceipt)
        .filter_by(bot_id=bot_id, slack_team_id=team_id, slack_event_id=event_id)
        .values(
            processing_status=status,
            error_info=error_info,
            updated_at=now,
            **({"processed_at": now} if status in {"processed", "failed", "ignored"} else {}),
        )
        .returning(SlackEventReceipt)
    )


async def latest_receipt(
    session: AsyncSession, *, bot_id: UUID, team_id: str | None, status: str | None
) -> SlackEventReceipt | None:
    query = sa.select(SlackEventReceipt).filter_by(bot_id=bot_id)
    if team_id is not None:
        query = query.filter_by(slack_team_id=team_id)
    if status is not None:
        query = query.filter_by(processing_status=status)
    return await session.scalar(
        query.order_by(SlackEventReceipt.received_at.desc(), SlackEventReceipt.updated_at.desc()).limit(1)
    )
