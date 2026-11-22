"""A persisted run payload restores the memory switch it was written with.

Payloads written before ``memory_enabled`` was always serialized carried the field only when memory was off, so a
payload without it restores with memory on. A job queued with no request context ran with no resolved memory consent,
so it restores with memory off. The boundary is a real background child job row in PostgreSQL, read back by the
background-completion enqueue that turns it into the root follow-up job.
"""

from __future__ import annotations

import json
from typing import Any

import pytest
import sqlalchemy as sa

from framework.batch import job_store
from framework.database.connection import get_database
from framework.services import background_follow_up_jobs

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.sub_agents]


async def _rewrite_child_request_context(job_id: str, request_context: dict[str, Any] | None) -> None:
    db = await get_database()
    async with db.async_session_factory() as session, session.begin():
        await session.execute(
            sa.text(
                "UPDATE batch_jobs SET metadata=jsonb_set(metadata, '{config,request_context}', "
                "CAST(:request_context AS jsonb)) WHERE id=:id"
            ),
            {"id": job_id, "request_context": json.dumps(request_context)},
        )


async def _enqueued_follow_up_memory_enabled(state) -> bool:
    db = await get_database()
    async with db.async_session_factory() as session, session.begin():
        job_id, _dispatch = await background_follow_up_jobs.enqueue_background_follow_up_job(
            session=session, tenant_id=state.tenant, payload=state.payload
        )
    return (await job_store.get_status(job_id))["metadata"]["config"]["request_context"]["memory_enabled"]


async def test_persisted_child_payload_without_memory_enabled_loads_with_memory_on(completion_intent):
    """Fails when a child job persisted before memory_enabled was always written no longer loads, or loads with
    memory off although its run had memory on."""
    state = completion_intent
    legacy_request_context = dict(
        (await job_store.get_status(state.source_id))["metadata"]["config"]["request_context"]
    )
    del legacy_request_context["memory_enabled"]
    await _rewrite_child_request_context(state.source_id, legacy_request_context)
    persisted = (await job_store.get_status(state.source_id))["metadata"]["config"]["request_context"]
    assert "memory_enabled" not in persisted

    assert await _enqueued_follow_up_memory_enabled(state) is True


async def test_persisted_child_payload_without_a_request_context_loads_with_memory_off(completion_intent):
    """Fails when a child job queued without a request context, which had no resolved memory consent, loads with
    memory on."""
    state = completion_intent
    await _rewrite_child_request_context(state.source_id, None)
    assert (await job_store.get_status(state.source_id))["metadata"]["config"]["request_context"] is None

    assert await _enqueued_follow_up_memory_enabled(state) is False
