"""Tenant-local topic persistence. Claims and terminal markers never expire."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime
import hashlib
import json
from typing import TYPE_CHECKING, Any
from uuid import UUID, uuid4

from sqlalchemy import text

from agentflow_core.conversation_topics import SCHEDULED_JOB_TYPE
from agentflow_core.conversation_topics.models import (
    Classification,
    Topic,
    TopicOverview,
    TopicProcessingStatus,
    TopicSettings,
    TopicWrite,
)
from agentflow_core.conversation_topics.population import TOPIC_POPULATION_SQL
from agentflow_core.database.bounded_transaction import TimeoutProfile, apply_profile
from agentflow_core.database.connection import tenant_session_scope, tenant_write_scope
from agentflow_core.database.migration_models import visible_root_message_sql
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.security.redaction import redact_text
from agentflow_core.utils.async_tasks import await_cancellation_safe
from agentflow_core.utils.background_retry import BACKOFF_SECONDS_SQL, retry_parameters
from agentflow_core.utils.scheduled_job_time import calculate_next_run

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

logger = get_logger()
TOPIC_COLORS = ("#4285F4", "#8E24AA", "#0A8043", "#EF6C00", "#AD1557", "#009688")
SCHEDULE = "*/5 * * * *"
# Historical inactive chats stay outside collection; new activity on an old chat can qualify.
ELIGIBLE = f"""
    {TOPIC_POPULATION_SQL}
    AND c.last_message_at >= (SELECT activity_start_at FROM conversation_topic_settings)
    AND c.last_message_at <= now() - interval '24 hours'
    AND NOT EXISTS (SELECT 1 FROM conversation_runs r WHERE r.conversation_id = c.id
                    AND r.status IN ('queued', 'running'))
    AND EXISTS (SELECT 1 FROM conversation_parts cp WHERE cp.conversation_id = c.id
                AND {visible_root_message_sql("cp")} AND cp.part_type = 'user' AND length(cp.content) > 0)
"""  # noqa: S608  # QRY-5[sql-builder]: TOPIC_POPULATION_SQL constant and visible_root_message_sql with literal alias 'cp'
RETRYABLE = "p.status = 'retry' AND p.failure_streak < :max_streak AND p.retry_not_before <= now()"


async def catalog(*, session: AsyncSession | None = None) -> tuple[TopicSettings, list[Topic], int]:
    async with tenant_session_scope(session) as scoped:
        row = (await scoped.execute(text("SELECT * FROM conversation_topic_settings"))).mappings().one()
        topics = (await scoped.execute(text("SELECT * FROM conversation_topics ORDER BY name, id"))).mappings().all()
        return (
            TopicSettings(**{k: row[k] for k in TopicSettings.model_fields}),
            [Topic(**t) for t in topics],
            row["revision"],
        )


async def overview() -> TopicOverview:
    settings, topics, _ = await catalog()
    return TopicOverview(settings=settings, topics=topics, processing=await processing_status())


async def processing_status() -> TopicProcessingStatus:
    """Bounded read-only diagnostics; never classifies or retries conversations."""
    # Boundary: the diagnostic timeout profile is transaction-local, so this never joins a caller's session.
    async with tenant_session_scope(None) as session:
        await apply_profile(session, TimeoutProfile.DIAGNOSTIC_READ)
        row = (
            (
                await session.execute(
                    text("""SELECT activity_start_at, last_run_at,
            cycle_pending, run_expires_at, last_error, last_result,
            coalesce((SELECT jsonb_object_agg(status, total) FROM
                (SELECT status, count(*) AS total FROM conversation_topic_progress GROUP BY status) counts),
                '{}'::jsonb) AS status_counts FROM conversation_topic_settings""")
                )
            )
            .mappings()
            .one()
        )
        issues = (
            (
                await session.execute(
                    text("""SELECT conversation_id, status, error, updated_at
            FROM conversation_topic_progress WHERE status IN ('failed', 'too_large', 'dispatching')
            ORDER BY updated_at DESC, conversation_id LIMIT 10""")
                )
            )
            .mappings()
            .all()
        )
    values = dict(row)
    values["last_error"] = redact_text(row["last_error"]) if row["last_error"] is not None else None
    values["issues"] = [
        {**issue, "error": redact_text(issue["error"]) if issue["error"] is not None else None} for issue in issues
    ]
    return TopicProcessingStatus.model_validate(values)


async def save_settings(value: TopicSettings, *, session: AsyncSession | None = None) -> None:
    async with tenant_write_scope(session) as scoped:
        current = (await scoped.execute(text("SELECT * FROM conversation_topic_settings FOR UPDATE"))).mappings().one()
        if all(current[key] == expected for key, expected in value.model_dump().items()):
            return
        count = (await scoped.execute(text("SELECT count(*) FROM conversation_topics WHERE active"))).scalar_one()
        if count > value.max_topics:
            raise ValueError("Archive topics before lowering the category limit.")
        await scoped.execute(
            text("""UPDATE conversation_topic_settings SET enabled=:enabled,
            allow_creation=:allow_creation, max_topics=:max_topics, revision=revision+1"""),
            value.model_dump(),
        )
        schedule = SCHEDULE
        await scoped.execute(
            text("""INSERT INTO scheduled_jobs
            (id, job_type, schedule, timezone, active, next_run_at, created_at, updated_at)
            VALUES (gen_random_uuid(), :job, :schedule, 'UTC', :enabled, :next, now(), now())
            ON CONFLICT (job_type) DO UPDATE SET schedule=:schedule, next_run_at=:next,
                active=EXCLUDED.active, updated_at=now()
        """),
            {
                "job": SCHEDULED_JOB_TYPE,
                "schedule": schedule,
                "next": calculate_next_run(schedule, "UTC"),
                "enabled": value.enabled,
            },
        )


async def save_topic(value: TopicWrite, topic_id: str | None = None, *, session: AsyncSession | None = None) -> None:
    if topic_id == "other":
        raise ValueError("Other is reserved and cannot be edited.")
    if value.name == "Other":
        raise ValueError("Other is a reserved topic name. Choose a different name.")
    async with tenant_write_scope(session) as scoped:
        settings = (
            await scoped.execute(text("SELECT max_topics FROM conversation_topic_settings FOR UPDATE"))
        ).scalar_one()
        current = None
        if topic_id is not None:
            current = (
                (
                    await scoped.execute(
                        text("SELECT name,description,active FROM conversation_topics WHERE id=:id"), {"id": topic_id}
                    )
                )
                .mappings()
                .one_or_none()
            )
            if current is None:
                raise ValueError("Topic does not exist.")
        count = (await scoped.execute(text("SELECT count(*) FROM conversation_topics WHERE active"))).scalar_one()
        if value.active and (current is None or not current["active"]) and count >= settings:
            raise ValueError("The active topic limit has been reached.")
        params = {**value.model_dump(), "id": topic_id or str(uuid4())}
        if topic_id is None:
            await scoped.execute(
                text(
                    "INSERT INTO conversation_topics (id,name,description,active,color,source) "
                    "VALUES (:id,:name,:description,:active,:color,'admin')"
                ),
                params,
            )
        else:
            await scoped.execute(
                text(
                    "UPDATE conversation_topics SET name=:name, description=:description, "
                    "active=:active, color=:color WHERE id=:id"
                ),
                params,
            )
        if current is None or any(current[key] != getattr(value, key) for key in ("name", "description", "active")):
            await scoped.execute(text("UPDATE conversation_topic_settings SET revision=revision+1"))


@dataclass(frozen=True)
class RunClaim:
    token: str
    cutoff: datetime


async def begin_run(*, session: AsyncSession | None = None) -> RunClaim | None:
    """Claim one bounded worker slice; an unfinished cycle keeps its eligibility snapshot."""
    token = str(uuid4())
    async with tenant_write_scope(session) as scoped:
        row = (
            await scoped.execute(
                text("""UPDATE conversation_topic_settings SET
            last_run_at=CASE WHEN cycle_pending THEN last_run_at ELSE now() END,
            cycle_pending=true, run_token=CAST(:token AS uuid),
            run_expires_at=now() + interval '6 minutes', last_error=NULL
            WHERE enabled AND (run_expires_at IS NULL OR run_expires_at <= now())
            RETURNING last_run_at"""),
                {"token": token},
            )
        ).first()
    return RunClaim(token, row[0]) if row else None


async def end_run(
    claim: RunClaim,
    result: dict[str, int],
    error: str | None = None,
    *,
    pending: bool = False,
    session: AsyncSession | None = None,
) -> None:
    async with tenant_write_scope(session) as scoped:
        owned = (
            await scoped.execute(
                text("""UPDATE conversation_topic_settings
            SET last_result=CAST(:result AS jsonb), last_error=:error,
                cycle_pending=:pending, run_token=NULL, run_expires_at=NULL
            WHERE run_token=CAST(:token AS uuid) RETURNING enabled"""),
                {"result": json.dumps(result), "error": error, "pending": pending, "token": claim.token},
            )
        ).first()
        if owned and owned[0] and pending:
            # The scheduler has already advanced the cron occurrence. Bring only this
            # job forward; its ordinary durable execution claim owns the next slice.
            await scoped.execute(
                text("""UPDATE scheduled_jobs
                SET next_run_at=least(next_run_at, now() + interval '1 minute'), updated_at=now()
                WHERE job_type=:job AND active"""),
                {"job": SCHEDULED_JOB_TYPE},
            )


async def candidates(limit: int, cutoff: datetime | None = None) -> list[str]:
    # Boundary: the fast-read timeout profile is transaction-local, so this never joins a caller's session.
    async with tenant_session_scope(None) as session:
        # Bound database work even when most historical conversations are already terminal.
        await apply_profile(session, TimeoutProfile.FAST_READ)
        rows = await session.execute(
            text(f"""SELECT c.id FROM conversations c
            LEFT JOIN conversation_topic_progress p ON p.conversation_id=c.id
            WHERE {ELIGIBLE} AND (SELECT enabled FROM conversation_topic_settings)
            AND (CAST(:cutoff AS timestamptz) IS NULL
                OR c.last_message_at <= CAST(:cutoff AS timestamptz) - interval '24 hours')
            AND (p.conversation_id IS NULL OR ({RETRYABLE}))
            ORDER BY c.last_message_at, c.id LIMIT :limit
        """),  # noqa: S608  # QRY-5[module-constant]: ELIGIBLE/RETRYABLE module constants
            {**retry_parameters(), "limit": limit, "cutoff": cutoff},
        )
        return list(rows.scalars())


async def claim(conversation_id: str) -> str | None:
    token = str(uuid4())
    owned = False
    try:
        # Boundary (QRY-1): the claim commits here; the handler below releases one whose commit may have landed.
        async with tenant_session_scope(None) as session:
            result = await session.execute(
                text(f"""INSERT INTO conversation_topic_progress AS p
            (conversation_id,status,claim_token)
            SELECT c.id, 'claimed', CAST(:token AS uuid) FROM conversations c
            WHERE c.id=:id AND {ELIGIBLE}
            AND (SELECT enabled FROM conversation_topic_settings)
            ON CONFLICT (conversation_id) DO UPDATE SET status='claimed', claim_token=EXCLUDED.claim_token,
                updated_at=now()
            WHERE {RETRYABLE}
            RETURNING conversation_id"""),  # noqa: S608  # QRY-5[module-constant]: ELIGIBLE/RETRYABLE module constants
                {**retry_parameters(), "id": conversation_id, "token": token},
            )
            owned = result.first() is not None
            await session.commit()
    except (asyncio.CancelledError, Exception):
        # A commit can succeed before cancellation or a lost acknowledgement
        # reaches us. The caller has not received this token and cannot dispatch.
        if owned:
            try:
                await await_cancellation_safe(finish(conversation_id, token, "retry", benign=True))
            except (asyncio.CancelledError, Exception) as cleanup_error:  # noqa: BLE001 -- preserve acquisition failure
                logger.warning(
                    "Conversation topic claim release interrupted",
                    event="conversation_topics.claim_release_failed",
                    data={"error_type": type(cleanup_error).__name__},
                    exc_info=True,
                )
        raise
    return token if owned else None


async def transcript(conversation_id: str, *, session: AsyncSession | None = None) -> list[dict[str, Any]]:
    async with tenant_session_scope(session) as scoped:
        result = await scoped.execute(
            text(f"""SELECT cp.id, cp.seq, cp.part_type, cp.content FROM conversation_parts cp
            WHERE cp.conversation_id=:id AND {visible_root_message_sql("cp")}
            ORDER BY cp.seq, cp.id"""),  # noqa: S608  # QRY-5[sql-builder]: visible_root_message_sql with a literal alias
            {"id": conversation_id},
        )
        return [dict(row) for row in result.mappings()]


def digest(rows: list[dict[str, Any]]) -> str:
    return hashlib.sha256(json.dumps(rows, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


async def prepare(
    conversation_id: str,
    token: str,
    rows: list[dict[str, Any]],
    model: str,
    revision: int,
    *,
    session: AsyncSession | None = None,
) -> bool:
    async with tenant_write_scope(session) as scoped:
        result = await scoped.execute(
            text(f"""UPDATE conversation_topic_progress p SET status='dispatching',
            source_digest=:digest, source_ids=CAST(:ids AS jsonb), model=:model,
            catalog_revision=:revision, updated_at=now()
            FROM conversations c WHERE c.id=p.conversation_id AND c.id=:id AND p.claim_token=CAST(:token AS uuid)
            AND p.status='claimed' AND {ELIGIBLE}
            AND (SELECT enabled AND revision=:revision FROM conversation_topic_settings)
            RETURNING p.conversation_id"""),  # noqa: S608  # QRY-5[module-constant]: ELIGIBLE module constant
            {
                "id": conversation_id,
                "token": token,
                "digest": digest(rows),
                "ids": json.dumps([r["id"] for r in rows]),
                "model": model,
                "revision": revision,
            },
        )
        owned = result.first() is not None
        return owned


async def finish(
    conversation_id: str,
    token: str,
    status: str,
    error: str | None = None,
    *,
    benign: bool = False,
    session: AsyncSession | None = None,
) -> None:
    async with tenant_write_scope(session) as scoped:
        await scoped.execute(
            text(f"""UPDATE conversation_topic_progress p SET status=CASE
            WHEN :status='retry' AND NOT :benign AND p.failure_streak+1 >= :max_streak THEN 'failed'
            ELSE :status END, error=:error,
            failure_streak=p.failure_streak + CASE WHEN :benign THEN 0 ELSE 1 END,
            retry_not_before=now() + ({BACKOFF_SECONDS_SQL} * interval '1 second'), updated_at=now()
            WHERE conversation_id=:id AND claim_token=CAST(:token AS uuid) AND status IN ('claimed','dispatching')
        """),  # noqa: S608  # QRY-5[module-constant]: BACKOFF_SECONDS_SQL module constant
            {
                **retry_parameters(),
                "id": conversation_id,
                "token": token,
                "status": status,
                "error": error,
                "benign": benign,
            },
        )


async def apply_result(
    conversation_id: str,
    token: str,
    result: Classification,
    rows: list[dict[str, Any]],
    revision: int,
    *,
    session: AsyncSession | None = None,
) -> bool:
    async with tenant_write_scope(session) as scoped:
        settings_row = (
            (await scoped.execute(text("SELECT * FROM conversation_topic_settings FOR UPDATE"))).mappings().one()
        )
        conversation = (
            await scoped.execute(
                text("SELECT archived_at IS NULL FROM conversations WHERE id=:id FOR UPDATE"), {"id": conversation_id}
            )
        ).scalar_one_or_none()
        progress = (
            (
                await scoped.execute(
                    text(
                        "SELECT status, claim_token FROM conversation_topic_progress "
                        "WHERE conversation_id=:id FOR UPDATE"
                    ),
                    {"id": conversation_id},
                )
            )
            .mappings()
            .first()
        )
        if progress is None:
            return False
        if progress["status"] == "succeeded":
            return True
        if str(progress["claim_token"]) != token or progress["status"] != "dispatching":
            raise ValueError("Classification ownership changed.")
        # Lock the included rows before checking their exact content; new appended messages are irrelevant.
        current = (
            (
                await scoped.execute(
                    text(f"""SELECT cp.id, cp.seq, cp.part_type, cp.content FROM conversation_parts cp
            WHERE cp.conversation_id=:id AND cp.id=ANY(CAST(:ids AS text[])) AND {visible_root_message_sql("cp")}
            ORDER BY cp.seq,cp.id FOR UPDATE"""),  # noqa: S608  # QRY-5[sql-builder]: visible_root_message_sql with a literal alias
                    {"id": conversation_id, "ids": [r["id"] for r in rows]},
                )
            )
            .mappings()
            .all()
        )
        if not conversation or digest([dict(r) for r in current]) != digest(rows):
            raise ValueError("Conversation source changed after classification.")
        if settings_row["revision"] != revision:
            raise ValueError("Topic catalog or settings changed during classification.")
        topic_rows = (await scoped.execute(text("SELECT * FROM conversation_topics"))).mappings().all()
        settings = TopicSettings(**{k: settings_row[k] for k in TopicSettings.model_fields})
        result.validate_catalog([Topic(**t) for t in topic_rows], settings)
        ids = list(result.existing_topic_ids)
        if result.new_topic is not None:
            new_id = str(uuid4())
            await scoped.execute(
                text(
                    "INSERT INTO conversation_topics(id,name,description,color,source) "
                    "VALUES (:id,:name,:description,:color,'model')"
                ),
                {
                    "id": new_id,
                    "color": TOPIC_COLORS[UUID(new_id).int % len(TOPIC_COLORS)],
                    **result.new_topic.model_dump(),
                },
            )
            await scoped.execute(text("UPDATE conversation_topic_settings SET revision=revision+1"))
            ids.append(new_id)
        await scoped.execute(
            text(
                "INSERT INTO conversation_topic_assignments(conversation_id,topic_id) "
                "SELECT :id, unnest(CAST(:topics AS text[]))"
            ),
            {"id": conversation_id, "topics": ids},
        )
        await scoped.execute(
            text(
                "UPDATE conversation_topic_progress SET status='succeeded', error=NULL, updated_at=now() "
                "WHERE conversation_id=:id"
            ),
            {"id": conversation_id},
        )
        return True


async def assignments(conversation_ids: list[str], *, session: AsyncSession | None = None) -> dict[str, list[Topic]]:
    if not conversation_ids:
        return {}
    async with tenant_session_scope(session) as scoped:
        rows = (
            await scoped.execute(
                text("""SELECT a.conversation_id, t.* FROM conversation_topic_assignments a
            JOIN conversation_topics t ON t.id=a.topic_id WHERE a.conversation_id=ANY(CAST(:ids AS text[]))
            ORDER BY t.name"""),
                {"ids": conversation_ids},
            )
        ).mappings()
        result: dict[str, list[Topic]] = {}
        for row in rows:
            result.setdefault(row["conversation_id"], []).append(Topic(**{k: row[k] for k in Topic.model_fields}))
        return result
