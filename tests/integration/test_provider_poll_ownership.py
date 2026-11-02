"""PostgreSQL regressions for multi-replica provider-batch polling ownership."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import os

import pytest
import sqlalchemy as sa

from framework.batch.job_store import (
    BatchJobClaimLost,
    JobMetadata,
    ProviderPollOwnership,
    checkpoint_provider_batch_submission_intent,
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
from framework.batch.processor import _record_provider_batch_usage_event, _serialize_provider_charge_plan
from framework.billing.attempt_funding import AttemptFundingEvidence
from framework.billing.attempt_price_snapshot import snapshot_provider_rate_card
from framework.billing.provider_dispatch_attempt import arm_provider_dispatch_attempt
from framework.billing.provider_rate_cards import ProviderRateCard, ProviderRateEntry
from framework.database.connection import get_database
from framework.identity.principal import PrincipalRef
from framework.llm.litellm_service import ProviderChargePlan
from tests.utils.real_data_factory import RealTestDataFactory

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


def _provider_batch_charge_plan() -> ProviderChargePlan:
    effective_at = datetime.now(timezone.utc)
    dimensions = {"service_tier": "batch"}
    entries = tuple(
        ProviderRateEntry(
            model="openai/gpt-5.4-mini",
            operation="chat_completion",
            meter=meter,
            unit="token",
            unit_size=Decimal("1000"),
            unit_price=unit_price,
            dimensions=dimensions,
        )
        for meter, unit_price in (
            ("input_tokens", Decimal("0.001")),
            ("output_tokens", Decimal("0.002")),
            ("cached_input_tokens", Decimal("0.0001")),
            ("cache_write_input_tokens", Decimal("0.001")),
        )
    )
    return ProviderChargePlan(
        installation_id="provider-poll-test-installation",
        billing_scope_id="provider-poll-test-scope",
        credential_version_id="provider-poll-test-credential",
        provider="openai",
        operation="chat_completion",
        effective_at=effective_at,
        request_dimensions=dimensions,
        rate_card=ProviderRateCard(
            rate_card_id="provider-poll-test-rate-card",
            billing_scope_id=None,
            provider="openai",
            source="integration-test",
            source_version="v1",
            currency="USD",
            effective_from=effective_at,
            entries=entries,
        ),
    )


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


async def _admitted_batch_attempt(job_id: str) -> dict[str, str]:
    """Durable evidence for the job's admitted attempt, priced from its captured card."""
    tenant_id = os.environ["TENANT"]
    charge_plan = _provider_batch_charge_plan()
    funding = AttemptFundingEvidence(
        tenant_id=tenant_id,
        captured_at=datetime.now(timezone.utc),
        context=None,
        user_id=_OWNER_USER_ID,
        principal_type="human",
    )
    snapshot = snapshot_provider_rate_card(
        rate_card=charge_plan.rate_card,
        model_name="openai/gpt-5.4-mini",
        operation="chat_completion",
        request_dimensions=charge_plan.request_dimensions,
        ceiling_usd=Decimal("1"),
        conservative=False,
    )
    attempt = await arm_provider_dispatch_attempt(
        tenant_id=tenant_id,
        usage_event_key=f"provider_batch_usage_{job_id}",
        budget_reservation_release=None,
        dispatchable=True,
        dispatch_evidence={
            "funding": funding.model_dump(mode="json", by_alias=True),
            "provider": "openai",
            "model_name": "openai/gpt-5.4-mini",
            "operation": "provider_batch",
            "pricing_operation": "chat_completion",
            "installation_id": charge_plan.installation_id,
            "billing_scope_id": charge_plan.billing_scope_id,
            "credential_version_id": charge_plan.credential_version_id,
            "principal_type": "human",
            "request_digest": "a" * 64,
            "price_snapshot": snapshot.to_payload(),
        },
    )
    assert attempt is not None
    return {"attempt_id": attempt.attempt_id, "usage_event_key": attempt.usage_event_key}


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
    assert await checkpoint_provider_batch_submission_intent(
        processing,
        provider="openai",
        model="openai/gpt-5.4-mini",
        item_count=1,
        request_digest="b" * 64,
        execution_charge_plan=_serialize_provider_charge_plan(_provider_batch_charge_plan()),
        dispatch_attempt=await _admitted_batch_attempt(job_id),
    )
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

    from framework.llm import litellm_service

    # Keep the durable usage intent in the outbox instead of applying it inline.
    monkeypatch.setattr(litellm_service, "schedule_outbox_apply", lambda *_args: None)
    await _record_provider_batch_usage_event(
        job_id=job_id,
        request=request,
        tenant_id=os.environ["TENANT"],
        owner_user_id=_OWNER_USER_ID,
        provider_metadata=provider_metadata,
        item_results=item_results,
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
        job_created_at=claim_b_record.job["created_at"],
    )

    with pytest.raises(BatchJobClaimLost):
        await complete_provider_batch_poll(claim_a, {"provider_status": "completed"}, item_results)
    assert await complete_provider_batch_poll(claim_b, {"provider_status": "completed"}, item_results)

    db = await get_database()
    async with db.async_session_factory() as session:
        usage_intents = await session.scalar(
            sa.text(
                """
                SELECT COUNT(*)
                FROM persistence_outbox
                WHERE handler = 'record_llm_usage'
                  AND usage_event_key = :usage_event_key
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
