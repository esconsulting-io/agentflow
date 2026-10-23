"""Read-only topic aggregates, grouped by conversation creation week in UTC."""

from datetime import date, timedelta

from pydantic import BaseModel, Field
from sqlalchemy import text

from framework.database.connection import get_async_session
from framework.database.migration_models import visible_root_message_sql


class FeedbackCounts(BaseModel):
    positive: int = 0
    negative: int = 0


class TopicSeries(BaseModel):
    id: str
    name: str
    color: str
    active: bool
    counts: list[int]
    feedback: FeedbackCounts = Field(default_factory=FeedbackCounts)


class TopicAnalytics(BaseModel):
    weeks: list[date]
    conversations: list[int]
    classified: list[int]
    topics: list[TopicSeries]


async def analytics(start: date, end: date) -> TopicAnalytics:
    """Two bounded aggregate queries; no transcripts, provider calls or writes."""
    weeks = []
    week = start - timedelta(days=start.weekday())
    while week < end:
        weeks.append(week)
        week += timedelta(days=7)
    predicate = """c.is_active AND (c.origin_type IS NULL OR c.origin_type NOT IN ('agent_lab', 'system_chat'))
        AND c.created_at >= :start AND c.created_at < :end"""
    params = {"start": start, "end": end}
    async with get_async_session() as session:
        await session.execute(text("SET LOCAL statement_timeout = '5s'"))
        totals = (
            (
                await session.execute(
                    text(f"""
            SELECT date_trunc('week', c.created_at)::date AS week, count(*) AS conversations,
                count(*) FILTER (WHERE EXISTS (SELECT 1 FROM conversation_topic_assignments a
                    WHERE a.conversation_id = c.id)) AS classified
            FROM conversations c WHERE {predicate} GROUP BY 1
        """),
                    params,
                )
            )
            .mappings()
            .all()
        )
        rows = (
            (
                await session.execute(
                    text(f"""
            WITH feedback AS (
                SELECT cp.conversation_id, count(*) FILTER (WHERE cp.feedback = 'thumbs_up') AS positive,
                    count(*) FILTER (WHERE cp.feedback = 'thumbs_down') AS negative
                FROM conversation_parts cp JOIN conversations c ON c.id = cp.conversation_id
                WHERE {predicate} AND cp.part_type = 'agent_text' AND {visible_root_message_sql("cp")}
                    AND cp.feedback IN ('thumbs_up', 'thumbs_down')
                GROUP BY cp.conversation_id
            )
            SELECT t.id, t.name, t.color, t.active, date_trunc('week', c.created_at)::date AS week, count(*) AS count,
                coalesce(sum(f.positive), 0)::bigint AS positive,
                coalesce(sum(f.negative), 0)::bigint AS negative
            FROM conversations c JOIN conversation_topic_assignments a ON a.conversation_id = c.id
            JOIN conversation_topics t ON t.id = a.topic_id
            LEFT JOIN feedback f ON f.conversation_id = c.id
            WHERE {predicate} GROUP BY t.id, t.name, t.color, t.active, 5
            ORDER BY t.name, t.id
        """),
                    params,
                )
            )
            .mappings()
            .all()
        )
    by_week = {row["week"]: row for row in totals}
    series: dict[str, TopicSeries] = {}
    indices = {week: index for index, week in enumerate(weeks)}
    for row in rows:
        if row["id"] not in series:
            series[row["id"]] = TopicSeries(
                id=row["id"], name=row["name"], color=row["color"], active=row["active"], counts=[0] * len(weeks)
            )
        series[row["id"]].counts[indices[row["week"]]] = row["count"]
        series[row["id"]].feedback.positive += row["positive"]
        series[row["id"]].feedback.negative += row["negative"]
    return TopicAnalytics(
        weeks=weeks,
        conversations=[by_week[w]["conversations"] if w in by_week else 0 for w in weeks],
        classified=[by_week[w]["classified"] if w in by_week else 0 for w in weeks],
        topics=sorted(series.values(), key=lambda t: (-sum(t.counts), t.name, t.id)),
    )
