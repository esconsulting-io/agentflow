"""Keyset listings (QRY-4): consecutive pages cover every row exactly once, in order, even when sort keys tie."""

from __future__ import annotations

from datetime import datetime, timezone

import pytest
import sqlalchemy as sa

from agentflow_core.batch.job_listing import JobListPosition, list_jobs
from agentflow_core.batch.job_store import create_job, get_results
from agentflow_core.database.admin_audit_store import list_audit_events, record_audit_event_in_session
from agentflow_core.database.connection import get_database
from agentflow_core.job_admission import JobMetadata
from tests.fixtures.principals import canonical_test_user_id
from tests.utils.real_data_factory import RealTestDataFactory

pytestmark = [
    pytest.mark.integration,
    pytest.mark.database,
    pytest.mark.usefixtures("processing_tenant"),
]

_TIED_AT = datetime(2026, 11, 1, 12, tzinfo=timezone.utc)


async def test_list_jobs_pages_tied_created_at_by_id_without_gaps_or_repeats() -> None:
    user_id = canonical_test_user_id(f"auth0|{RealTestDataFactory.create_unique_id('keyset-user')}")
    job_ids = [RealTestDataFactory.create_unique_id(f"keyset-job-{index}") for index in range(5)]
    for job_id in job_ids:
        assert await create_job(job_id, user_id, [], JobMetadata(operation="label")) is None
    db = await get_database()
    async with db.async_session_factory() as session:
        # Every job shares one created_at, so only the id tie-breaker can order and resume the pages.
        await session.execute(
            sa.text("UPDATE batch_jobs SET created_at = :at WHERE id = ANY(:ids)"), {"at": _TIED_AT, "ids": job_ids}
        )
        await session.commit()

    seen: list[str] = []
    after: JobListPosition | None = None
    while True:
        page, total = await list_jobs(user_id=user_id, after=after, limit=2)
        assert total == 5
        seen.extend(job["id"] for job in page)
        if len(page) < 2:
            break
        after = JobListPosition(created_at=page[-1]["created_at"], id=page[-1]["id"])

    assert seen == sorted(job_ids, reverse=True)
    # An old client's offset page (ES-1039, one release) is the same rows in the same order.
    legacy, _ = await list_jobs(user_id=user_id, limit=2, legacy_offset=2)
    assert [job["id"] for job in legacy] == seen[2:4]


async def test_get_results_pages_by_item_index() -> None:
    job_id = RealTestDataFactory.create_unique_id("keyset-results")
    items = [{"text": f"item-{index}"} for index in range(5)]
    assert await create_job(job_id, None, items, JobMetadata(operation="label")) is None

    first = await get_results(job_id, limit=2)
    second = await get_results(job_id, limit=2, after_index=first[-1]["index"])
    rest = await get_results(job_id, limit=2, after_index=second[-1]["index"])

    assert [row["index"] for row in (*first, *second, *rest)] == [0, 1, 2, 3, 4]
    assert [row["index"] for row in await get_results(job_id, limit=2, legacy_offset=3)] == [3, 4]


async def test_list_audit_events_pages_tied_created_at_by_id() -> None:
    resource_id = RealTestDataFactory.create_unique_id("keyset-audit")
    db = await get_database()
    async with db.async_session_factory() as session:
        # One transaction: now() is constant, so every event ties on created_at.
        for _ in range(5):
            await record_audit_event_in_session(
                session,
                tenant_name="tenant",
                actor_user_id="actor",
                actor_principal_kind="human",
                action="keyset_test",
                resource_type="keyset_test",
                resource_id=resource_id,
                before=None,
                after=None,
            )
        await session.commit()
        expected = [
            str(row.id)
            for row in await session.execute(
                sa.text("SELECT id FROM admin_audit_events WHERE resource_id = :rid ORDER BY id DESC"),
                {"rid": resource_id},
            )
        ]

    seen: list[str] = []
    after: tuple[datetime, str] | None = None
    while True:
        page = await list_audit_events(resource_type="keyset_test", action="keyset_test", limit=2, after=after)
        page = [event for event in page if event.resource_id == resource_id]
        seen.extend(event.id for event in page)
        if len(page) < 2:
            break
        after = (page[-1].created_at, page[-1].id)

    assert seen == expected


async def test_list_audit_events_legacy_offset_matches_keyset_order() -> None:
    """An old client's offset page (ES-1039, one release) skips rows in the keyset order."""
    action = RealTestDataFactory.create_unique_id("legacy-offset-audit")
    db = await get_database()
    async with db.async_session_factory() as session:
        for _ in range(4):
            await record_audit_event_in_session(
                session,
                tenant_name="tenant",
                actor_user_id="actor",
                actor_principal_kind="human",
                action=action,
                resource_type="keyset_test",
                resource_id=action,
                before=None,
                after=None,
            )
        await session.commit()

    everything = [event.id for event in await list_audit_events(action=action, limit=10)]
    skipped = [event.id for event in await list_audit_events(action=action, limit=2, legacy_offset=1)]

    assert len(everything) == 4
    assert skipped == everything[1:3]
