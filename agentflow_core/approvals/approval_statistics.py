"""Durable approval metrics without loading request arguments or process-local history."""

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING

import sqlalchemy as sa
from sqlalchemy.exc import SQLAlchemyError

from agentflow_core.artifacts.type_names import APPROVAL_ARTIFACT_TYPE
from agentflow_core.database.connection import get_database
from agentflow_core.models.approval_models import ApprovalStats
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.utils.db_session import session_scope

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

logger = get_logger()


class ApprovalStatisticsUnavailable(RuntimeError):
    """Durable approval metrics could not be read; local counters are not a substitute."""


@dataclass(frozen=True)
class ApprovalDashboardStatistics:
    total_pending: int
    expiring_soon: int
    total_today: int
    approval_rate: float
    avg_response_time: float


@dataclass(frozen=True)
class ApprovalStatisticsSnapshot:
    tools: dict[str, ApprovalStats]
    dashboard: ApprovalDashboardStatistics


_STATISTICS = sa.text("""
WITH requests AS (
    SELECT id, content->>'tool_id' AS tool_id, content->>'tool_name' AS tool_name,
           content->>'user_id' AS user_id, (content->>'timestamp')::timestamptz AS requested_at,
           state->>'status' AS status, (state->>'responded_at')::timestamptz AS responded_at,
           (CASE WHEN state->>'escalated' = 'true' THEN state->>'expires_at'
                 ELSE content->>'expires_at' END)::timestamptz AS expires_at
    FROM artifact_instances
    WHERE artifact_type = :artifact_type AND draft_owner_call_id IS NULL
      AND (CAST(:tool_id AS text) IS NULL OR content->>'tool_id' = :tool_id)
), timings AS (
    SELECT *, CASE WHEN status IN ('pending', 'orphaned') THEN NULL
                   WHEN status = 'timeout' THEN expires_at
                   WHEN responded_at IS NULL THEN NULL
                   ELSE least(responded_at, expires_at) END AS ended_at,
           row_number() OVER (PARTITION BY tool_id ORDER BY requested_at DESC, id DESC) AS latest
    FROM requests
)
SELECT tool_id, grouping(tool_id) AS summary,
       max(tool_name) FILTER (WHERE latest = 1) AS tool_name,
       count(*) AS total_requests,
       count(*) FILTER (WHERE status = 'approved') AS approved_count,
       count(*) FILTER (WHERE status = 'denied') AS denied_count,
       count(*) FILTER (WHERE status = 'timeout') AS timeout_count,
       count(*) FILTER (WHERE status = 'cancelled') AS cancelled_count,
       count(*) FILTER (WHERE status = 'orphaned') AS orphaned_count,
       min(requested_at) AS first_request, max(requested_at) AS last_request,
       coalesce(avg(extract(epoch FROM ended_at - requested_at))
                FILTER (WHERE ended_at >= requested_at), 0) AS avg_response_time,
       count(*) FILTER (WHERE requested_at >= :day_start AND requested_at < :day_end) AS total_today,
       count(*) FILTER (WHERE status = 'pending' AND user_id = :approver_id
                        AND (expires_at IS NULL OR expires_at >= :now)) AS total_pending,
       count(*) FILTER (WHERE status = 'pending' AND user_id = :approver_id
                        AND expires_at >= :now AND expires_at < :expiring_before) AS expiring_soon,
       count(*) FILTER (WHERE tool_id IS NULL OR tool_name IS NULL OR requested_at IS NULL
                        OR status IS NULL OR status NOT IN
                        ('pending','approved','denied','timeout','cancelled','orphaned')) AS invalid_count
FROM timings
GROUP BY GROUPING SETS ((tool_id), ())
HAVING (CAST(:include_tools AS boolean) OR grouping(tool_id) = 1)
""")


async def load_approval_statistics(
    *,
    tool_id: str | None = None,
    approver_id: str | None = None,
    now: datetime | None = None,
    include_tools: bool = True,
    session: "AsyncSession | None" = None,
) -> ApprovalStatisticsSnapshot:
    instant = datetime.now(timezone.utc) if now is None else now.astimezone(timezone.utc)
    day_start = instant.replace(hour=0, minute=0, second=0, microsecond=0)
    try:
        db = await get_database()
        async with session_scope(db, session) as read_session:
            rows = (
                (
                    await read_session.execute(
                        _STATISTICS,
                        {
                            "artifact_type": APPROVAL_ARTIFACT_TYPE,
                            "include_tools": include_tools,
                            "tool_id": tool_id,
                            "approver_id": approver_id,
                            "now": instant,
                            "day_start": day_start,
                            "day_end": day_start + timedelta(days=1),
                            "expiring_before": instant + timedelta(minutes=10),
                        },
                    )
                )
                .mappings()
                .all()
            )
        tools: dict[str, ApprovalStats] = {}
        dashboard = None
        for row in rows:
            if row["invalid_count"]:
                raise ValueError("Approval metric fields are invalid")
            total = row["total_requests"]
            rate = row["approved_count"] / total if total else 0.0
            if row["summary"]:
                dashboard = ApprovalDashboardStatistics(
                    total_pending=row["total_pending"],
                    expiring_soon=row["expiring_soon"],
                    total_today=row["total_today"],
                    approval_rate=rate,
                    avg_response_time=float(row["avg_response_time"]),
                )
            else:
                tools[row["tool_id"]] = ApprovalStats(
                    **{
                        key: row[key]
                        for key in (
                            "tool_id",
                            "tool_name",
                            "total_requests",
                            "approved_count",
                            "denied_count",
                            "timeout_count",
                            "cancelled_count",
                            "orphaned_count",
                            "first_request",
                            "last_request",
                        )
                    },
                    success_rate=rate,
                    avg_response_time=float(row["avg_response_time"]),
                )
        if dashboard is None:
            raise ValueError("Approval aggregate summary is missing")
        return ApprovalStatisticsSnapshot(tools=tools, dashboard=dashboard)
    except (SQLAlchemyError, ConnectionError, TimeoutError, OSError, ValueError) as exc:
        logger.warning(
            "Durable approval statistics unavailable",
            event="approval.statistics_unavailable",
            data={"error_type": type(exc).__name__},
        )
        raise ApprovalStatisticsUnavailable("Approval statistics are temporarily unavailable") from exc
