"""A native provider batch is admitted, held and settled at the price frozen before submission."""

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import AsyncMock
import uuid

import pytest
import sqlalchemy as sa

from agentflow_core.batch import processor, provider_batch_pricing
from agentflow_core.batch.models import CompletionRequest
from agentflow_core.budget.errors import BudgetLimitReached
from agentflow_core.budget.funder_policy_changes import (
    deliver_funder_policy_change,
    prepare_funder_policy_change_in_session,
)
from agentflow_core.config import settings as config
from agentflow_core.database.job_control.job_claim import BatchJobOwnership
from agentflow_core.llm import litellm_service as llm
from agentflow_core.llm.billing import provider_charge_plan as charge_plans
from agentflow_core.llm.billing.provider_charge_plan import ProviderChargePlan
from agentflow_core.usage_contracts.attempt_price_snapshot import AttemptPriceSnapshot
from agentflow_core.usage_contracts.llm_usage_outbox import LlmUsageOutboxPayload
from agentflow_core.utils.principal_ref import PrincipalRef
from tests.component.llm.test_litellm_service_core import _resolved_credentials
from tests.integration.test_funder_recovery import recovery_stack

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

_TENANT = "budget-disposable"
_MODEL = "openai/gpt-5.4-mini"
_OWNER = PrincipalRef(
    provider="auth0",
    issuer="https://tenant.example.auth0.com/",
    subject="auth0|provider-batch-owner",
    kind="human",
).user_id


def _request() -> CompletionRequest:
    return CompletionRequest.model_validate(
        {
            "execution_mode": "provider_batch",
            "model": _MODEL,
            "operation": "sentiment",
            "max_tokens": 200,
            "items": [
                {"id": "email-1", "content": "I love the product."},
                {"id": "email-2", "content": "The setup was confusing and support never replied to my ticket."},
            ],
        }
    )


async def _admit(monkeypatch, context) -> tuple[ProviderChargePlan, llm.ProviderDispatchAttempt]:
    # The queued job as the batch API stored it: the caller's funding and no runtime scope.
    stored_job = {
        "metadata": {"budget_context": context.model_dump(mode="json"), "runtime_scope_snapshot": None},
    }
    monkeypatch.setattr(processor, "get_status", AsyncMock(return_value=stored_job))
    charge_plan = await charge_plans.capture_provider_charge_plan(
        model=_MODEL,
        operation="chat_completion",
        credentials=_resolved_credentials({"api_key": "captured-key"}),
        effective_at=datetime.now(timezone.utc),
        request_dimensions={"service_tier": "batch"},
        tenant_id=_TENANT,
    )
    attempt = await processor._admit_provider_batch_attempt(
        ownership=BatchJobOwnership(
            job_id="job-provider-batch",
            token=uuid.uuid4(),
            generation=1,
            owner_id="worker-1",
            lease_expires_at=datetime.now(timezone.utc),
        ),
        tenant_id=_TENANT,
        owner_user_id=_OWNER,
        requested_model=_MODEL,
        request=_request(),
        charge_plan=charge_plan,
    )
    return charge_plan, attempt


async def _attempt_row(sessions, attempt) -> dict:
    async with sessions() as session:
        return dict(
            (
                await session.execute(
                    sa.text("SELECT phase, evidence FROM provider_attempt_evidence WHERE attempt_id = :id"),
                    {"id": uuid.UUID(attempt.attempt_id)},
                )
            )
            .mappings()
            .one()
        )


async def _policy_cap(sessions, authority, fence, cap: str):
    async with sessions() as session:
        change = await prepare_funder_policy_change_in_session(
            session, previous=fence, cap_usd=Decimal(cap), actor="qa", reason="provider batch admission"
        )
        await session.commit()
    return await deliver_funder_policy_change(sessions, authority, change_id=change)


async def test_provider_batch_holds_the_sum_of_its_items_and_settles_against_the_frozen_snapshot(monkeypatch):
    from agentflow_core.budget import funder_runtime

    async with recovery_stack(monkeypatch) as (sessions, _database, context, fence, authority):
        monkeypatch.setattr(config.settings, "ENVIRONMENT", "test")
        monkeypatch.setattr(funder_runtime.funder_runtime, "authority", authority)
        charge_plan, attempt = await _admit(monkeypatch, context)

        row = await _attempt_row(sessions, attempt)
        dispatch = row["evidence"]["dispatch_evidence"]
        snapshot = AttemptPriceSnapshot.from_payload(dispatch["price_snapshot"])
        assert row["phase"] == "dispatchable"
        assert (dispatch["operation"], dispatch["pricing_operation"]) == ("provider_batch", "chat_completion")
        assert dispatch["credential_version_id"] == charge_plan.credential_version_id
        assert dispatch["funding"]["user_id"] == _OWNER
        estimate = dispatch["reservation_estimate"]
        assert estimate["output_tokens"] == 200
        assert len(estimate["item_input_tokens"]) == 2
        assert all(tokens > 0 for tokens in estimate["item_input_tokens"])
        assert snapshot.request_dimensions["service_tier"] == "batch"
        assert snapshot.ceiling_usd > 0
        assert (await authority.read(fence)).reserved_usd == snapshot.ceiling_usd

        provider_metadata = {
            "provider": "openai",
            "model": _MODEL,
            "provider_batch_id": "batch-external-1",
            "item_count": 2,
            "submission": {
                "agentflow_execution_charge_plan": provider_batch_pricing._serialize_provider_charge_plan(charge_plan),
                "agentflow_dispatch_attempt": {
                    "attempt_id": attempt.attempt_id,
                    "usage_event_key": attempt.usage_event_key,
                },
            },
        }
        item_results = [
            {
                "index": index,
                "success": True,
                "result": {"sentiment": "positive"},
                "error": None,
                "usage": {"prompt_tokens": 40, "completion_tokens": 10},
            }
            for index in range(2)
        ]
        job_created_at = datetime.now(timezone.utc)
        for _replay in range(2):
            await processor._record_provider_batch_usage_event(
                job_id="job-provider-batch",
                request=_request(),
                tenant_id=_TENANT,
                owner_user_id=_OWNER,
                provider_metadata=provider_metadata,
                item_results=item_results,
                job_created_at=job_created_at,
            )

        assert (await _attempt_row(sessions, attempt))["phase"] == "settled"
        async with sessions() as session:
            usage = (
                (
                    await session.execute(
                        sa.text(
                            "SELECT payload FROM provider_attempt_transitions "
                            "WHERE phase='settled' AND attempt_id=CAST(:attempt AS uuid)"
                        ),
                        {"attempt": attempt.attempt_id},
                    )
                )
                .scalars()
                .all()
            )
        assert len(usage) == 1
        event = LlmUsageOutboxPayload.decode(usage[0])
        assert event.price_snapshot == snapshot
        assert event.execution_charge is not None
        assert all(snapshot.contains_charge_line(line) for line in event.execution_charge.lines)
        state = await authority.read(fence)
        assert state.reserved_usd == 0
        assert state.settled_usd == event.execution_charge.total
        assert 0 < state.settled_usd < snapshot.ceiling_usd


async def test_provider_batch_over_its_funders_cap_is_refused_before_any_hold(monkeypatch):
    from agentflow_core.budget import funder_runtime

    async with recovery_stack(monkeypatch) as (sessions, _database, context, fence, authority):
        monkeypatch.setattr(config.settings, "ENVIRONMENT", "test")
        monkeypatch.setattr(funder_runtime.funder_runtime, "authority", authority)
        fence = await _policy_cap(sessions, authority, fence, "0")

        with pytest.raises(BudgetLimitReached):
            await _admit(monkeypatch, context)

        async with sessions() as session:
            phases = (await session.execute(sa.text("SELECT phase FROM provider_attempt_evidence"))).scalars().all()
        assert phases == ["rejected"]
        assert (await authority.read(fence)).reserved_usd == 0


async def test_provider_rejected_batch_releases_its_admitted_hold(monkeypatch):
    from agentflow_core.budget import funder_runtime

    async with recovery_stack(monkeypatch) as (sessions, _database, context, fence, authority):
        monkeypatch.setattr(config.settings, "ENVIRONMENT", "test")
        monkeypatch.setattr(funder_runtime.funder_runtime, "authority", authority)
        charge_plan, attempt = await _admit(monkeypatch, context)
        assert (await authority.read(fence)).reserved_usd > 0

        await processor._record_unsent_provider_batch_attempt(
            attempt,
            tenant_id=_TENANT,
            charge_plan=charge_plan,
            model=_MODEL,
            provider_started=True,
            error_type="ProviderBatchNotAcceptedError",
        )

        assert (await _attempt_row(sessions, attempt))["phase"] == "rejected"
        state = await authority.read(fence)
        assert (state.reserved_usd, state.settled_usd) == (0, 0)


async def test_unknown_provider_batch_keeps_its_hold_until_the_completion_window_plus_margin(monkeypatch):
    """A batch still in flight after the generic 24 h unknown window can still be billed by the provider."""
    from agentflow_core.batch.provider_batches import PROVIDER_BATCH_COMPLETION_WINDOW_HOURS
    from agentflow_core.budget import funder_runtime
    from agentflow_core.budget.provider_dispatch_attempt import record_provider_dispatch_unknown
    from agentflow_core.workers import funder_recovery_worker as worker
    from tests.integration.test_budget_hold_release import admitted

    monkeypatch.setattr(config.settings, "AGENTFLOW_BUDGET_UNKNOWN_HOLD_HOURS", 24)
    monkeypatch.setattr(config.settings, "AGENTFLOW_PROVIDER_BATCH_HOLD_MARGIN_HOURS", 48)
    batch_hold = timedelta(hours=PROVIDER_BATCH_COMPLETION_WINDOW_HOURS + 48)
    async with recovery_stack(monkeypatch) as (sessions, _database, context, fence, authority):
        monkeypatch.setattr(config.settings, "ENVIRONMENT", "test")
        monkeypatch.setattr(funder_runtime.funder_runtime, "authority", authority)
        worker._authority.set(authority)
        _charge_plan, batch = await _admit(monkeypatch, context)
        chat = await admitted(sessions, authority, fence, context, age=timedelta(hours=25))
        for attempt in (batch, chat):
            await record_provider_dispatch_unknown(attempt, reason="interrupted_dispatch_requires_outcome")

        async def age(attempt, by: timedelta) -> None:
            # Fault-injection clock seam for this disposable schema: evidence is
            # immutable by trigger, so only this backdating write bypasses it.
            async with sessions() as session:
                await session.execute(sa.text("SET LOCAL session_replication_role = replica"))
                await session.execute(
                    sa.text("UPDATE provider_attempt_evidence SET created_at = :at WHERE attempt_id = :id"),
                    {"at": datetime.now(timezone.utc) - by, "id": uuid.UUID(attempt.attempt_id)},
                )
                await session.commit()

        async def expired_attempts() -> set[str]:
            async with sessions() as session:
                return {
                    str(attempt_id)
                    for attempt_id in (
                        await session.scalars(
                            sa.text("SELECT attempt_id FROM funder_delivery_events WHERE kind = 'expire'")
                        )
                    ).all()
                }

        # Past the generic unknown window but inside the batch window + margin: only the chat hold ends.
        await age(batch, timedelta(hours=25))
        assert (await worker.handle_funder_reservation_recovery(_TENANT, {}))["unknown_holds_expired"] == 1
        assert await expired_attempts() == {chat.attempt_id}

        await age(batch, batch_hold - timedelta(minutes=5))
        assert (await worker.handle_funder_reservation_recovery(_TENANT, {}))["unknown_holds_expired"] == 0

        await age(batch, batch_hold + timedelta(minutes=5))
        assert (await worker.handle_funder_reservation_recovery(_TENANT, {}))["unknown_holds_expired"] == 1
        assert await expired_attempts() == {chat.attempt_id, batch.attempt_id}
