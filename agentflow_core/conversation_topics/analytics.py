"""Read-only topic aggregates, grouped by conversation creation week in UTC."""

from datetime import date, timedelta

from pydantic import BaseModel, Field
from sqlalchemy import text

from agentflow_core.conversation_topics.population import TOPIC_POPULATION_SQL
from agentflow_core.database.bounded_transaction import TimeoutProfile, apply_profile
from agentflow_core.database.connection import tenant_session_scope
from agentflow_core.database.migration_models import visible_root_message_sql


class FeedbackCounts(BaseModel):
    positive: int = 0
    negative: int = 0


class FeedbackQuality(FeedbackCounts):
    responses: int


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
    unclassified_feedback: FeedbackCounts
    feedback_quality: FeedbackQuality


async def analytics(start: date, end: date) -> TopicAnalytics:
    """One scoped aggregate query; no transcripts, provider calls or writes."""
    weeks = []
    week = start - timedelta(days=start.weekday())
    while week < end:
        weeks.append(week)
        week += timedelta(days=7)
    predicate = f"""{TOPIC_POPULATION_SQL}
        AND c.created_at >= :start AND c.created_at < :end"""
    params = {"start": start, "end": end}
    # Boundary: the diagnostic timeout profile is transaction-local, so this read never joins a caller's session.
    async with tenant_session_scope(None) as session:
        await apply_profile(session, TimeoutProfile.DIAGNOSTIC_READ)
        aggregate_rows = (
            (
                await session.execute(
                    text(f"""
                WITH selected AS MATERIALIZED (
                    SELECT c.id, date_trunc('week', c.created_at)::date AS week
                    FROM conversations c WHERE {predicate}
                ), assignments AS MATERIALIZED (
                    SELECT a.conversation_id, a.topic_id, c.week
                    FROM conversation_topic_assignments a JOIN selected c ON c.id = a.conversation_id
                ), classified AS MATERIALIZED (
                    SELECT DISTINCT conversation_id FROM assignments
                ), feedback AS (
                    SELECT cp.conversation_id,
                        count(*) AS responses,
                        count(*) FILTER (WHERE cp.feedback = 'thumbs_up') AS positive,
                        count(*) FILTER (WHERE cp.feedback = 'thumbs_down') AS negative
                    FROM conversation_parts cp JOIN selected c ON c.id = cp.conversation_id
                    WHERE cp.part_type = 'agent_text' AND {visible_root_message_sql("cp")}
                    GROUP BY cp.conversation_id
                )
                SELECT 'total' AS row_type, NULL::text AS id, NULL::text AS name, NULL::text AS color,
                    NULL::boolean AS active, c.week, count(*) AS count,
                    count(a.conversation_id) AS classified,
                    coalesce(sum(f.positive) FILTER (WHERE a.conversation_id IS NULL), 0)::bigint AS positive,
                    coalesce(sum(f.negative) FILTER (WHERE a.conversation_id IS NULL), 0)::bigint AS negative,
                    coalesce(sum(f.responses), 0)::bigint AS responses,
                    coalesce(sum(f.positive), 0)::bigint AS all_positive,
                    coalesce(sum(f.negative), 0)::bigint AS all_negative
                FROM selected c LEFT JOIN classified a ON a.conversation_id = c.id
                LEFT JOIN feedback f ON f.conversation_id = c.id GROUP BY c.week
                UNION ALL
                SELECT 'topic', t.id, t.name, t.color, t.active, a.week, count(*), NULL::bigint,
                    coalesce(sum(f.positive), 0)::bigint, coalesce(sum(f.negative), 0)::bigint,
                    NULL::bigint, NULL::bigint, NULL::bigint
                FROM assignments a JOIN conversation_topics t ON t.id = a.topic_id
                LEFT JOIN feedback f ON f.conversation_id = a.conversation_id
                GROUP BY t.id, t.name, t.color, t.active, a.week
            """),  # noqa: S608  # QRY-5[sql-builder]: TOPIC_POPULATION_SQL module constant; values are bind params
                    params,
                )
            )
            .mappings()
            .all()
        )
        totals = [row for row in aggregate_rows if row["row_type"] == "total"]
        rows = [row for row in aggregate_rows if row["row_type"] == "topic"]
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
        conversations=[by_week[w]["count"] if w in by_week else 0 for w in weeks],
        classified=[by_week[w]["classified"] if w in by_week else 0 for w in weeks],
        topics=sorted(series.values(), key=lambda t: (-sum(t.counts), t.name, t.id)),
        unclassified_feedback=FeedbackCounts(
            positive=sum(row["positive"] for row in totals),
            negative=sum(row["negative"] for row in totals),
        ),
        feedback_quality=FeedbackQuality(
            responses=sum(row["responses"] for row in totals),
            positive=sum(row["all_positive"] for row in totals),
            negative=sum(row["all_negative"] for row in totals),
        ),
    )
