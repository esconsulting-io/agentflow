"""Old synthetic admission failures are retired only with durable no-dispatch proof."""

from dataclasses import replace
from datetime import datetime, timezone
import importlib

from alembic.migration import MigrationContext
from alembic.operations import Operations
import pytest
import sqlalchemy as sa

from framework.billing.attempt_evidence import transition_attempt_in_session
from framework.billing.llm_usage_outbox import LlmUsageOutboxPayload
from framework.billing.rejected_admission_usage import archive_rejected_admission_usage
from framework.services import outbox_handlers, outbox_service
from tests.integration.test_durable_attempt_evidence import arm, isolated_attempts, record, scope
from tests.integration.test_funder_admission import prepared

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


async def install_archive(database):
    async with database.begin() as conn:

        def upgrade(sync):
            with Operations.context(MigrationContext.configure(sync)):
                importlib.import_module("migrations.versions.0236_rejected_admission_usage").upgrade()

        await conn.run_sync(upgrade)
        await conn.run_sync(upgrade)


def synthetic_payload(attempt, **overrides):
    return LlmUsageOutboxPayload.decode(
        {
            "usage_event_key": attempt.usage_event_key,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "tenant_name": attempt.tenant_id,
            "provider": "openai",
            "model_name": "openai/gpt-5.4-mini",
            "success": False,
            "error_type": "BudgetEnforcementUnavailable",
            "accounting_contract_version": 1,
            "pricing_version": "qa",
            **overrides,
        }
    ).to_payload()


@pytest.mark.parametrize(
    "case",
    [
        "prepared",
        "dispatchable",
        "unknown",
        "provider_rejected",
        "different_reason",
        "tokens",
        "other_error",
        "wrong_model",
        "wrong_tenant",
        "missing",
    ],
)
async def test_no_archive_without_matching_durable_non_dispatch_proof(monkeypatch, case):
    async with isolated_attempts(monkeypatch) as (sessions, database):
        await install_archive(database)
        attempt = await prepared(
            scope("negative"), dispatchable=case in {"dispatchable", "unknown", "provider_rejected"}
        )
        async with sessions() as session:
            if case not in {"prepared", "dispatchable"}:
                await transition_attempt_in_session(
                    session,
                    attempt_id=attempt.attempt_id,
                    tenant_id=attempt.tenant_id,
                    usage_event_key=attempt.usage_event_key,
                    phase="unknown" if case == "unknown" else "rejected",
                    payload={
                        "reason": "different" if case == "different_reason" else "admission_did_not_authorize_dispatch"
                    },
                )
                await session.commit()
            overrides = {
                "tokens": {"input_tokens": 1},
                "other_error": {"error_type": "TimeoutError"},
                "wrong_model": {"model_name": "other"},
                "wrong_tenant": {"tenant_name": "other"},
                "missing": {"usage_event_key": "absent"},
            }.get(case, {})
            payload = synthetic_payload(attempt, **overrides)
            event = LlmUsageOutboxPayload.decode(payload)
            if case == "wrong_tenant":
                with pytest.raises(ValueError, match="active tenant"):
                    await archive_rejected_admission_usage(session, event, payload)
            else:
                assert await archive_rejected_admission_usage(session, event, payload) is False
            assert await session.scalar(sa.text("SELECT count(*) FROM rejected_admission_usage_archive")) == 0


@pytest.mark.parametrize("error_type", ["BudgetLimitReached", "BudgetEnforcementUnavailable"])
@pytest.mark.parametrize(
    "reason", ["admission_did_not_authorize_dispatch", "user_admission_did_not_authorize_dispatch"]
)
async def test_worker_archives_proven_non_dispatch_and_replays_after_lost_ack(monkeypatch, error_type, reason):
    async with isolated_attempts(monkeypatch) as (sessions, database):
        await install_archive(database)
        attempt = await prepared(scope("archive-test"))
        async with sessions() as session:
            await transition_attempt_in_session(
                session,
                attempt_id=attempt.attempt_id,
                tenant_id=attempt.tenant_id,
                usage_event_key=attempt.usage_event_key,
                phase="rejected",
                payload={"reason": reason},
            )
            await session.commit()
        payload = synthetic_payload(attempt, error_type=error_type)
        async with sessions() as session:
            await outbox_service.enqueue_outbox_in_session(session, "record_llm_usage", payload)
            await session.commit()
        # Commit the archive without acknowledging the queue, as on a worker crash.
        await outbox_handlers._record_llm_usage(payload)
        monkeypatch.setitem(outbox_service._handlers, "record_llm_usage", outbox_handlers._record_llm_usage)
        assert await outbox_service.drain_outbox(limit=1) == 1
        async with sessions() as session:
            assert await session.scalar(sa.text("SELECT count(*) FROM persistence_outbox")) == 0
            assert await session.scalar(sa.text("SELECT count(*) FROM llm_usage_events")) == 0
            assert await session.scalar(sa.text("SELECT count(*) FROM rejected_admission_usage_archive")) == 1
            assert await session.scalar(sa.text("SELECT payload FROM rejected_admission_usage_archive")) == payload
            assert await session.scalar(sa.text("SELECT phase FROM provider_attempt_evidence")) == "rejected"


async def test_paid_outcome_is_never_archived_even_with_admission_error_label(monkeypatch):
    async with isolated_attempts(monkeypatch) as (sessions, database):
        await install_archive(database)
        attempt = await arm(scope("paid"))
        await record(attempt)
        async with sessions() as session:
            payload = await session.scalar(sa.text("SELECT payload FROM persistence_outbox"))
            event = replace(
                LlmUsageOutboxPayload.decode(payload), success=False, error_type="BudgetEnforcementUnavailable"
            )
            assert event.execution_charge is not None
            assert await archive_rejected_admission_usage(session, event, event.to_payload()) is False
            assert await session.scalar(sa.text("SELECT count(*) FROM rejected_admission_usage_archive")) == 0
            assert await session.scalar(sa.text("SELECT count(*) FROM persistence_outbox")) == 1
