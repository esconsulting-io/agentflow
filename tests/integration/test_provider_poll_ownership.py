"""PostgreSQL regressions for multi-replica provider-batch polling ownership."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import os
from types import SimpleNamespace
from typing import Any

import pytest
import sqlalchemy as sa

from framework.batch.job_store import (
    BatchJobClaimLost,
    JobMetadata,
    ProviderPollOwnership,
    claim_submitted_provider_jobs,
    complete_provider_batch_poll,
    create_job,
    mark_cancelled,
    mark_processing,
    mark_provider_batch_submitted,
    refresh_provider_poll_lease,
    release_provider_poll_lease,
    verify_provider_poll_ownership,
)
from framework.batch.models import CompletionRequest
from framework.batch.processor import _record_provider_batch_usage_event
from framework.database.connection import get_database
from framework.identity.principal import PrincipalRef
from framework.services import outbox_service
from tests.utils.real_data_factory import RealTestDataFactory

# Read at import, before the autouse fixture clears REDIS_URL for the run.
_CONFIGURED_REDIS_URL = os.getenv("REDIS_URL")

pytestmark = [
    pytest.mark.integration,
    pytest.mark.database,
    pytest.mark.regression,
    pytest.mark.usefixtures("processing_tenant"),
]

_OWNER_USER_ID = PrincipalRef(
    provider="auth0",
    issuer="https://tenant.example.auth0.com/",
    subject=RealTestDataFactory.create_unique_id("provider-poll-owner"),
    kind="human",
).user_id


@pytest.fixture
async def provider_job_ids():
    job_ids = [RealTestDataFactory.create_unique_id("provider-poll") for _ in range(4)]
    yield job_ids
    db = await get_database()
    async with db.async_session_factory() as session:
        await session.execute(
            sa.text("DELETE FROM batch_jobs WHERE id = ANY(CAST(:job_ids AS VARCHAR(255)[]))"),
            {"job_ids": job_ids},
        )
        await session.execute(
            sa.text(
                """
                DELETE FROM persistence_outbox
                WHERE handler = 'record_llm_usage'
                  AND usage_event_key = ANY(CAST(:usage_keys AS TEXT[]))
                """
            ),
            {"usage_keys": [f"provider_batch_usage_{job_id}" for job_id in job_ids]},
        )
        await session.commit()


async def _create_submitted_provider_job(job_id: str) -> None:
    tenant_id = os.environ["TENANT"]
    await create_job(
        job_id,
        _OWNER_USER_ID,
        [{"content": "Classify this message"}],
        JobMetadata(
            operation="completion",
            tenant_id=tenant_id,
            config={
                "execution_mode": "provider_batch",
                "operation": "sentiment",
                "model": "openai/gpt-5.4-mini",
            },
        ),
    )
    processing = await mark_processing(job_id)
    assert processing is not None
    assert await mark_provider_batch_submitted(
        processing,
        {
            "provider": "openai",
            "model": "openai/gpt-5.4-mini",
            "provider_batch_id": f"external-{job_id}",
            "item_count": 1,
        },
    )


async def _expire_provider_poll_lease(job_id: str) -> None:
    db = await get_database()
    async with db.async_session_factory() as session:
        await session.execute(
            sa.text(
                """
                UPDATE batch_jobs
                SET provider_poll_lease_expires_at = :expired
                WHERE id = :job_id
                """
            ),
            {"job_id": job_id, "expired": datetime.now(timezone.utc) - timedelta(seconds=1)},
        )
        await session.commit()


async def _provider_job_row(job_id: str) -> dict[str, object]:
    db = await get_database()
    async with db.async_session_factory() as session:
        row = (
            (
                await session.execute(
                    sa.text(
                        """
                    SELECT status, processed_items, provider_poll_token,
                           provider_poll_generation, provider_poll_owner_id,
                           provider_poll_lease_expires_at, provider_poll_heartbeat_at
                    FROM batch_jobs
                    WHERE id = :job_id
                    """
                    ),
                    {"job_id": job_id},
                )
            )
            .mappings()
            .one()
        )
        return dict(row)


@pytest.mark.asyncio
async def test_two_concurrent_pollers_claim_disjoint_submitted_jobs(provider_job_ids: list[str]) -> None:
    """One set-based claim per poller distributes jobs without duplicate remote work."""
    for job_id in provider_job_ids:
        await _create_submitted_provider_job(job_id)

    first, second = await asyncio.gather(
        claim_submitted_provider_jobs(tenant_id=os.environ["TENANT"], limit=2),
        claim_submitted_provider_jobs(tenant_id=os.environ["TENANT"], limit=2),
    )
    first_ids = {claim.ownership.job_id for claim in first}
    second_ids = {claim.ownership.job_id for claim in second}
    assert len(first_ids) == 2
    assert len(second_ids) == 2
    assert first_ids.isdisjoint(second_ids)
    assert first_ids | second_ids == set(provider_job_ids)
    assert all(claim.ownership.owner_id for claim in [*first, *second])


@pytest.mark.asyncio
async def test_expired_poll_is_reclaimed_and_every_stale_owner_write_is_rejected(
    provider_job_ids: list[str],
) -> None:
    job_id = provider_job_ids[0]
    await _create_submitted_provider_job(job_id)
    claim_a = (await claim_submitted_provider_jobs(tenant_id=os.environ["TENANT"], limit=1))[0].ownership
    await _expire_provider_poll_lease(job_id)

    assert await refresh_provider_poll_lease(claim_a) is None
    assert not await verify_provider_poll_ownership(claim_a)
    claim_b = (await claim_submitted_provider_jobs(tenant_id=os.environ["TENANT"], limit=1))[0].ownership
    assert claim_b.token != claim_a.token
    assert claim_b.generation == claim_a.generation + 1

    before = await _provider_job_row(job_id)
    assert not await release_provider_poll_lease(claim_a, {"provider_status": "stale"})
    with pytest.raises(BatchJobClaimLost):
        await complete_provider_batch_poll(
            claim_a,
            {"provider_status": "completed"},
            [{"index": 0, "success": True, "result": {"stale": True}, "error": None}],
        )
    assert await _provider_job_row(job_id) == before
    assert await refresh_provider_poll_lease(claim_b) is not None


@pytest.mark.asyncio
async def test_crash_replay_persists_results_and_accounting_exactly_once(
    provider_job_ids: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Accounting-before-finalize survives lease takeover without duplicate spend or results."""
    job_id = provider_job_ids[0]
    await _create_submitted_provider_job(job_id)
    claim_a_record = (await claim_submitted_provider_jobs(tenant_id=os.environ["TENANT"], limit=1))[0]
    claim_a = claim_a_record.ownership
    job_created_at = claim_a_record.job["created_at"]
    provider_metadata = {
        **claim_a_record.job["metadata"]["provider_batch"],
        "provider_status": "completed",
    }
    item_results = [
        {
            "index": 0,
            "success": True,
            "result": {"sentiment": "positive"},
            "error": None,
            "usage": {"prompt_tokens": 2000, "completion_tokens": 1000},
        }
    ]
    request = CompletionRequest.model_validate(
        {
            "execution_mode": "provider_batch",
            "operation": "sentiment",
            "model": "openai/gpt-5.4-mini",
            "items": [{"content": "Classify this message"}],
        }
    )

    async def _enqueue_without_inline_apply(handler_name: str, payload: dict[str, Any]) -> str:
        return await outbox_service.enqueue_outbox(handler_name, payload, apply_inline=False)

    from framework.llm import litellm_service

    monkeypatch.setattr(litellm_service, "enqueue_outbox", _enqueue_without_inline_apply)

    # Batch accounting settles against the attempts admitted when the batch was
    # submitted, and those are restored from the database by reference. Admit a
    # real one rather than standing it in: the settle path reads the attempt's
    # own budget context to stamp the usage row, so a stub cannot produce a row
    # the canonical schema accepts.
    from config import settings as config_settings
    from framework.budget.providers import tenant_budget_context

    # The suite keeps ordinary tests off real Redis by clearing REDIS_URL, and
    # tests that need it opt back in. Budget admission is Redis-backed and
    # refuses fail-closed without it, so this test restores the configured URL.
    redis_url = os.environ.get("BUDGET_TEST_REDIS_URL") or _CONFIGURED_REDIS_URL
    if not redis_url:
        pytest.skip("REDIS_URL is required to admit a provider budget attempt")
    monkeypatch.setenv("REDIS_URL", redis_url)
    monkeypatch.setattr(config_settings, "REDIS_URL", redis_url)
    monkeypatch.setattr(litellm_service, "REDIS_URL", redis_url)
    monkeypatch.setattr(litellm_service, "_budget_redis", None, raising=False)
    monkeypatch.setattr(litellm_service, "_budget_redis_checked", False, raising=False)

    # The tenant policy enables a per-user cap, and admission refuses a context
    # whose guardrail identity cannot be resolved - the same fail-closed the
    # middleware avoids by binding one to every credential it admits.
    from framework.extensions.budget_context import attach_budget_guardrail_identity
    from framework.identity.principal import AuthenticatedPrincipal, parse_canonical_principal_id

    owner_principal = AuthenticatedPrincipal(
        identity=parse_canonical_principal_id(_OWNER_USER_ID),
        tenant_name=os.environ["TENANT"],
    )
    batch_budget_context = await attach_budget_guardrail_identity(
        principal=owner_principal,
        context=tenant_budget_context(os.environ["TENANT"]),
    )

    # Admission also requires the Redis epoch to be active, which a fresh
    # database leaves pending until recovery publishes one.
    db = await get_database()
    async with db.async_session_factory() as session:
        await session.execute(sa.text("UPDATE budget_redis_state SET state = 'active' WHERE singleton_id = 1"))
        await session.commit()

    admitted_attempt = await litellm_service.prepare_provider_budget_attempt_with_reservation(
        tenant_id=os.environ["TENANT"],
        context=SimpleNamespace(budget_context=batch_budget_context),
        event_key=f"provider_batch_usage_{job_id}",
        requested_model=request.model,
        resolved_model=request.model,
        reservation_usd=Decimal("1"),
        operation="provider_batch",
        service_tier=None,
        pricing_version="test-pricing",
    )
    assert admitted_attempt is not None
    budget_attempt_references = [
        {
            "period_start": admitted_attempt.admitted.plan.period.period_start.isoformat(),
            "operation_id": str(admitted_attempt.admitted.plan.operation_id),
        }
    ]
    await _record_provider_batch_usage_event(
        job_id=job_id,
        request=request,
        tenant_id=os.environ["TENANT"],
        owner_user_id=_OWNER_USER_ID,
        provider_metadata=provider_metadata,
        item_results=item_results,
        budget_attempt_references=budget_attempt_references,
        job_created_at=job_created_at,
    )

    # Simulate a hard crash after durable accounting but before result/terminal
    # persistence. The successor replays the same deterministic usage intent.
    await _expire_provider_poll_lease(job_id)
    claim_b_record = (await claim_submitted_provider_jobs(tenant_id=os.environ["TENANT"], limit=1))[0]
    claim_b = claim_b_record.ownership
    await _record_provider_batch_usage_event(
        job_id=job_id,
        request=request,
        tenant_id=os.environ["TENANT"],
        owner_user_id=_OWNER_USER_ID,
        provider_metadata=provider_metadata,
        item_results=item_results,
        budget_attempt_references=budget_attempt_references,
        job_created_at=claim_b_record.job["created_at"],
    )

    with pytest.raises(BatchJobClaimLost):
        await complete_provider_batch_poll(claim_a, {"provider_status": "completed"}, item_results)
    assert await complete_provider_batch_poll(claim_b, {"provider_status": "completed"}, item_results)

    db = await get_database()
    async with db.async_session_factory() as session:
        # Accounting settles inside the budget transaction now, so the replay's
        # exactly-once guarantee shows up as one durable usage row rather than
        # one pending outbox intent. Counting the row is the stronger check:
        # an intent can still be dropped before it is applied.
        usage_intents = await session.scalar(
            sa.text(
                """
                SELECT COUNT(*)
                FROM llm_usage_events
                WHERE usage_event_key = :usage_event_key
                """
            ),
            {"usage_event_key": f"provider_batch_usage_{job_id}"},
        )
        item = (
            (
                await session.execute(
                    sa.text(
                        """
                    SELECT status, result, processed_at
                    FROM batch_job_items
                    WHERE job_id = :job_id AND item_index = 0
                    """
                    ),
                    {"job_id": job_id},
                )
            )
            .mappings()
            .one()
        )
    assert usage_intents == 1
    assert item["status"] == "completed"
    assert item["result"] == {"sentiment": "positive"}
    assert item["processed_at"] is not None
    row = await _provider_job_row(job_id)
    assert row["status"] == "completed"
    assert row["processed_items"] == 1
    assert row["provider_poll_token"] is None


@pytest.mark.asyncio
async def test_user_cancellation_revokes_active_provider_poll_claim(provider_job_ids: list[str]) -> None:
    job_id = provider_job_ids[0]
    await _create_submitted_provider_job(job_id)
    ownership: ProviderPollOwnership = (await claim_submitted_provider_jobs(tenant_id=os.environ["TENANT"], limit=1))[
        0
    ].ownership

    assert await mark_cancelled(job_id, "Operation cancelled by user request")
    assert not await verify_provider_poll_ownership(ownership)
    assert not await release_provider_poll_lease(ownership)
    with pytest.raises(BatchJobClaimLost):
        await complete_provider_batch_poll(
            ownership,
            {"provider_status": "completed"},
            [{"index": 0, "success": True, "result": {"late": True}, "error": None}],
        )
    row = await _provider_job_row(job_id)
    assert row["status"] == "cancelled"
    assert row["provider_poll_token"] is None
