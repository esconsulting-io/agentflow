"""Set-based, idempotent daily reporting projections from settled usage events."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timezone
from decimal import Decimal
import json
from typing import Any
import uuid

import sqlalchemy as sa

from framework.budget.context import BudgetContext
from framework.budget.identity import canonical_dimension_set_key, canonical_reporting_lineage_key
from framework.budget.partitions import ensure_budget_period_partitions_in_session

MAX_ROLLUP_BATCH_SIZE = 1000


@dataclass(frozen=True, slots=True)
class SettledUsageEvent:
    """Typed immutable input required by the rollup projector."""

    event_id: uuid.UUID
    usage_event_key: str
    created_at: datetime
    subject_key: str
    attribution_subject_key: str
    budget_context_snapshot: dict[str, Any]
    provider: str
    served_model_name: str
    operation_name: str
    service_tier: str | None
    agent_id: str | None
    total_cost_usd: Decimal
    input_tokens: int
    output_tokens: int
    cached_tokens: int
    cache_write_tokens: int
    reasoning_tokens: int

    @property
    def usage_day(self) -> date:
        if self.created_at.tzinfo is None or self.created_at.utcoffset() is None:
            raise ValueError("usage event created_at must be timezone-aware")
        return self.created_at.astimezone(timezone.utc).date()


@dataclass(frozen=True, slots=True)
class UsageRollupCursor:
    created_at: datetime
    event_id: uuid.UUID


@dataclass(frozen=True, slots=True)
class UsageRollupBatchResult:
    scanned_events: int
    applied_projections: int
    cursor: UsageRollupCursor | None


def _event_dimension_rows(event: SettledUsageEvent) -> tuple[tuple[str, dict[str, str]], ...]:
    context = BudgetContext.model_validate(event.budget_context_snapshot)
    rows: list[tuple[str, dict[str, str]]] = [("total", {})]
    for schema, name, value in (
        ("model", "model", event.served_model_name),
        ("provider", "provider", event.provider),
        ("operation", "operation", event.operation_name),
        ("service_tier", "service_tier", event.service_tier),
        ("agent", "agent_id", event.agent_id),
    ):
        if value:
            rows.append((schema, {name: value}))
    identity = context.guardrail_identity
    if identity is not None and identity.status.value == "resolved":
        if identity.user_id:
            rows.append(("user", {"user_id": identity.user_id}))
        rows.extend(("team", {"team_id": team_id}) for team_id in identity.team_ids)
    return tuple(rows)


async def load_settled_usage_events_in_session(
    session: Any,
    *,
    after: UsageRollupCursor | None = None,
    limit: int = MAX_ROLLUP_BATCH_SIZE,
) -> tuple[SettledUsageEvent, ...]:
    """Read one bounded keyset page of exact-charge settled usage events."""

    if limit <= 0 or limit > MAX_ROLLUP_BATCH_SIZE:
        raise ValueError(f"rollup batch limit must be between 1 and {MAX_ROLLUP_BATCH_SIZE}")
    after_created_at = after.created_at if after else datetime.min.replace(tzinfo=timezone.utc)
    after_event_id = after.event_id if after else uuid.UUID(int=0)
    rows = (
        (
            await session.execute(
                sa.text(
                    """
                    SELECT id, usage_event_key, created_at, budget_subject_key,
                           attribution_subject_key, budget_context_snapshot,
                           provider, served_model_name, operation_name, service_tier,
                           agent_id, total_cost_usd, input_tokens, output_tokens,
                           cached_tokens, cache_write_tokens, reasoning_tokens
                    FROM llm_usage_events
                    WHERE usage_event_key IS NOT NULL
                      AND accounting_contract_version = 1
                      AND budget_subject_key IS NOT NULL
                      AND attribution_subject_key IS NOT NULL
                      AND budget_context_snapshot IS NOT NULL
                      AND (created_at, id) > (:after_created_at, :after_event_id)
                    ORDER BY created_at, id
                    LIMIT :limit
                    """
                ),
                {
                    "after_created_at": after_created_at,
                    "after_event_id": after_event_id,
                    "limit": limit,
                },
            )
        )
        .mappings()
        .all()
    )
    return tuple(
        SettledUsageEvent(
            event_id=row["id"],
            usage_event_key=str(row["usage_event_key"]),
            created_at=row["created_at"],
            subject_key=str(row["budget_subject_key"]),
            attribution_subject_key=str(row["attribution_subject_key"]),
            budget_context_snapshot=dict(row["budget_context_snapshot"]),
            provider=str(row["provider"]),
            served_model_name=str(row["served_model_name"] or row["provider"]),
            operation_name=str(row["operation_name"] or "unknown"),
            service_tier=(str(row["service_tier"]) if row["service_tier"] else None),
            agent_id=(str(row["agent_id"]) if row["agent_id"] else None),
            total_cost_usd=Decimal(row["total_cost_usd"]),
            input_tokens=int(row["input_tokens"]),
            output_tokens=int(row["output_tokens"]),
            cached_tokens=int(row["cached_tokens"]),
            cache_write_tokens=int(row["cache_write_tokens"]),
            reasoning_tokens=int(row["reasoning_tokens"]),
        )
        for row in rows
    )


async def apply_usage_rollups_in_session(
    session: Any,
    *,
    events: tuple[SettledUsageEvent, ...],
) -> int:
    """Apply one expanded batch exactly once with constant SQL round trips."""

    if not events:
        return 0
    if len(events) > MAX_ROLLUP_BATCH_SIZE:
        raise ValueError(f"rollup batch cannot exceed {MAX_ROLLUP_BATCH_SIZE} events")
    if len({event.usage_event_key for event in events}) != len(events):
        raise ValueError("rollup batch usage event keys must be unique")

    dimension_sets: dict[str, dict[str, str]] = {}
    expanded_rows: list[dict[str, object]] = []
    for event in events:
        context = BudgetContext.model_validate(event.budget_context_snapshot)
        lineage_key = canonical_reporting_lineage_key(context)
        for rollup_schema, dimensions in _event_dimension_rows(event):
            dimension_set_key = canonical_dimension_set_key(dimensions)
            dimension_sets[dimension_set_key] = dimensions
            expanded_rows.append(
                {
                    "usage_day": event.usage_day.isoformat(),
                    "usage_event_key": event.usage_event_key,
                    "rollup_schema": rollup_schema,
                    "lineage_key": lineage_key,
                    "subject_key": event.subject_key,
                    "attribution_subject_key": event.attribution_subject_key,
                    "dimension_set_key": dimension_set_key,
                    "total_cost_usd": format(event.total_cost_usd, "f"),
                    "embedding_cost_usd": (
                        format(event.total_cost_usd, "f") if event.operation_name == "embedding" else "0.00000000"
                    ),
                    "input_tokens": event.input_tokens,
                    "output_tokens": event.output_tokens,
                    "cached_tokens": event.cached_tokens,
                    "cache_write_tokens": event.cache_write_tokens,
                    "reasoning_tokens": event.reasoning_tokens,
                }
            )

    # ``usage_rollup_events`` and ``usage_daily_rollups`` are range partitioned by
    # ``usage_day`` with no default partition.  A batch may carry any historical
    # day (the activation backfill replays the whole legacy table) or cross a
    # month boundary, so cover the batch's months before writing.
    await ensure_budget_period_partitions_in_session(
        session,
        months={event.usage_day for event in events},
    )
    await session.execute(
        sa.text(
            """
            WITH rows AS (
                SELECT dimension_set_key, dimensions
                FROM jsonb_to_recordset(CAST(:rows AS jsonb)) AS item(
                    dimension_set_key text, dimensions jsonb
                )
            )
            INSERT INTO budget_dimension_sets (dimension_set_key, schema_version, dimensions)
            SELECT dimension_set_key, 1, dimensions FROM rows
            ON CONFLICT (dimension_set_key) DO NOTHING
            """
        ),
        {
            "rows": json.dumps(
                [{"dimension_set_key": key, "dimensions": dimensions} for key, dimensions in dimension_sets.items()],
                separators=(",", ":"),
                sort_keys=True,
            )
        },
    )
    members = [
        {
            "dimension_set_key": key,
            "dimension_name": name,
            "dimension_value": value,
        }
        for key, dimensions in dimension_sets.items()
        for name, value in dimensions.items()
    ]
    if members:
        await session.execute(
            sa.text(
                """
                WITH rows AS (
                    SELECT * FROM jsonb_to_recordset(CAST(:rows AS jsonb)) AS item(
                        dimension_set_key text, dimension_name text, dimension_value text
                    )
                )
                INSERT INTO budget_dimension_set_members (
                    dimension_set_key, dimension_name, dimension_value
                )
                SELECT dimension_set_key, dimension_name, dimension_value FROM rows
                ON CONFLICT (dimension_set_key, dimension_name) DO NOTHING
                """
            ),
            {"rows": json.dumps(members, separators=(",", ":"), sort_keys=True)},
        )

    applied = await session.scalar(
        sa.text(
            """
            WITH rows AS MATERIALIZED (
                SELECT * FROM jsonb_to_recordset(CAST(:rows AS jsonb)) AS item(
                    usage_day date, usage_event_key text, rollup_schema text,
                    lineage_key text, subject_key text, attribution_subject_key text,
                    dimension_set_key text, total_cost_usd numeric,
                    embedding_cost_usd numeric, input_tokens bigint, output_tokens bigint,
                    cached_tokens bigint, cache_write_tokens bigint, reasoning_tokens bigint
                )
            ), inserted_markers AS (
                INSERT INTO usage_rollup_events (
                    usage_day, usage_event_key, rollup_schema, dimension_set_key
                )
                SELECT usage_day, usage_event_key, rollup_schema, dimension_set_key
                FROM rows
                ON CONFLICT (usage_day, usage_event_key, rollup_schema, dimension_set_key) DO NOTHING
                RETURNING usage_day, usage_event_key, rollup_schema, dimension_set_key
            ), new_rows AS MATERIALIZED (
                SELECT row.*
                FROM rows row
                JOIN inserted_markers marker USING (
                    usage_day, usage_event_key, rollup_schema, dimension_set_key
                )
            ), aggregated AS (
                SELECT usage_day, rollup_schema, lineage_key, subject_key,
                       attribution_subject_key, dimension_set_key,
                       sum(total_cost_usd) AS total_cost_usd,
                       sum(embedding_cost_usd) AS embedding_cost_usd,
                       sum(input_tokens) AS input_tokens,
                       sum(output_tokens) AS output_tokens,
                       sum(cached_tokens) AS cached_tokens,
                       sum(cache_write_tokens) AS cache_write_tokens,
                       sum(reasoning_tokens) AS reasoning_tokens,
                       count(*) AS request_count
                FROM new_rows
                GROUP BY usage_day, rollup_schema, lineage_key, subject_key,
                         attribution_subject_key, dimension_set_key
            ), upserted AS (
                INSERT INTO usage_daily_rollups (
                    usage_day, rollup_schema, lineage_key, subject_key,
                    attribution_subject_key, dimension_set_key,
                    total_cost_usd, embedding_cost_usd, input_tokens, output_tokens,
                    cached_tokens, cache_write_tokens, reasoning_tokens,
                    request_count, source_event_count
                )
                SELECT usage_day, rollup_schema, lineage_key, subject_key,
                       attribution_subject_key, dimension_set_key,
                       total_cost_usd, embedding_cost_usd, input_tokens, output_tokens,
                       cached_tokens, cache_write_tokens, reasoning_tokens,
                       request_count, request_count
                FROM aggregated
                ON CONFLICT (
                    usage_day, rollup_schema, lineage_key, subject_key,
                    attribution_subject_key, dimension_set_key
                ) DO UPDATE SET
                    total_cost_usd = usage_daily_rollups.total_cost_usd + EXCLUDED.total_cost_usd,
                    embedding_cost_usd = usage_daily_rollups.embedding_cost_usd + EXCLUDED.embedding_cost_usd,
                    input_tokens = usage_daily_rollups.input_tokens + EXCLUDED.input_tokens,
                    output_tokens = usage_daily_rollups.output_tokens + EXCLUDED.output_tokens,
                    cached_tokens = usage_daily_rollups.cached_tokens + EXCLUDED.cached_tokens,
                    cache_write_tokens = usage_daily_rollups.cache_write_tokens + EXCLUDED.cache_write_tokens,
                    reasoning_tokens = usage_daily_rollups.reasoning_tokens + EXCLUDED.reasoning_tokens,
                    request_count = usage_daily_rollups.request_count + EXCLUDED.request_count,
                    source_event_count = usage_daily_rollups.source_event_count + EXCLUDED.source_event_count,
                    updated_at = now()
                RETURNING 1
            )
            SELECT count(*) FROM inserted_markers
            """
        ),
        {"rows": json.dumps(expanded_rows, separators=(",", ":"), sort_keys=True)},
    )
    return int(applied or 0)


async def project_next_usage_rollup_batch_in_session(
    session: Any,
    *,
    limit: int = MAX_ROLLUP_BATCH_SIZE,
) -> UsageRollupBatchResult:
    """Advance the durable keyset cursor in the same transaction as rollup writes."""

    await session.execute(
        sa.text(
            """
            INSERT INTO budget_projection_cursors (projection_name)
            VALUES ('usage_daily_rollups')
            ON CONFLICT (projection_name) DO NOTHING
            """
        )
    )
    cursor_row = (
        (
            await session.execute(
                sa.text(
                    """
                    SELECT cursor_created_at, cursor_event_id
                    FROM budget_projection_cursors
                    WHERE projection_name = 'usage_daily_rollups'
                    FOR UPDATE
                    """
                )
            )
        )
        .mappings()
        .one()
    )
    cursor = UsageRollupCursor(
        created_at=cursor_row["cursor_created_at"],
        event_id=cursor_row["cursor_event_id"],
    )
    events = await load_settled_usage_events_in_session(session, after=cursor, limit=limit)
    applied = await apply_usage_rollups_in_session(session, events=events)
    if not events:
        return UsageRollupBatchResult(scanned_events=0, applied_projections=0, cursor=None)
    last = events[-1]
    next_cursor = UsageRollupCursor(created_at=last.created_at, event_id=last.event_id)
    updated = await session.execute(
        sa.text(
            """
            UPDATE budget_projection_cursors
            SET cursor_created_at = :cursor_created_at,
                cursor_event_id = :cursor_event_id,
                version = version + 1,
                updated_at = now()
            WHERE projection_name = 'usage_daily_rollups'
              AND cursor_created_at = :prior_created_at
              AND cursor_event_id = :prior_event_id
            RETURNING version
            """
        ),
        {
            "cursor_created_at": next_cursor.created_at,
            "cursor_event_id": next_cursor.event_id,
            "prior_created_at": cursor.created_at,
            "prior_event_id": cursor.event_id,
        },
    )
    if updated.scalar_one_or_none() is None:
        raise RuntimeError("Usage rollup cursor changed while its batch was locked")
    return UsageRollupBatchResult(
        scanned_events=len(events),
        applied_projections=applied,
        cursor=next_cursor,
    )


__all__ = [
    "MAX_ROLLUP_BATCH_SIZE",
    "SettledUsageEvent",
    "UsageRollupBatchResult",
    "UsageRollupCursor",
    "apply_usage_rollups_in_session",
    "load_settled_usage_events_in_session",
    "project_next_usage_rollup_batch_in_session",
]
