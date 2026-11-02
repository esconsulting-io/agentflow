"""A native provider batch is admitted, held and settled at the price frozen before submission."""

from datetime import datetime, timezone
from decimal import Decimal
from unittest.mock import AsyncMock
import uuid

import pytest
import sqlalchemy as sa

from config import settings as config
from framework.batch import processor
from framework.batch.job_store import BatchJobOwnership
from framework.batch.models import CompletionRequest
from framework.billing.attempt_price_snapshot import AttemptPriceSnapshot
from framework.billing.llm_usage_outbox import LlmUsageOutboxPayload
from framework.budget.funder_policy_changes import deliver_funder_policy_change, prepare_funder_policy_change_in_session
from framework.identity.principal import PrincipalRef
from framework.llm import litellm_service as llm
from tests.component.llm.test_litellm_service_core import _resolved_credentials
from tests.integration.test_funder_recovery import recovery_stack

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

_TENANT = "es268-disposable"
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


async def _admit(monkeypatch, context) -> tuple[llm.ProviderChargePlan, llm.ProviderDispatchAttempt]:
    monkeypatch.setattr(processor, "_provider_batch_job_budget_context", AsyncMock(return_value=context))
    charge_plan = await llm.capture_provider_charge_plan(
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
    from framework.budget import funder_runtime

    monkeypatch.setattr(config, "AGENTFLOW_CHAT_BUDGET_ENFORCEMENT_ENABLED", True)
    async with recovery_stack(monkeypatch) as (sessions, _database, context, fence, authority):
        monkeypatch.setattr(config.settings, "ENVIRONMENT", "test")
        monkeypatch.setattr(funder_runtime, "_authority", authority)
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
                "agentflow_execution_charge_plan": processor._serialize_provider_charge_plan(charge_plan),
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
                            "SELECT payload FROM persistence_outbox WHERE handler = 'record_llm_usage' "
                            "AND usage_event_key = :key"
                        ),
                        {"key": attempt.usage_event_key},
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
    from framework.budget import funder_runtime

    monkeypatch.setattr(config, "AGENTFLOW_CHAT_BUDGET_ENFORCEMENT_ENABLED", True)
    async with recovery_stack(monkeypatch) as (sessions, _database, context, fence, authority):
        monkeypatch.setattr(config.settings, "ENVIRONMENT", "test")
        monkeypatch.setattr(funder_runtime, "_authority", authority)
        fence = await _policy_cap(sessions, authority, fence, "0")

        with pytest.raises(llm.BudgetLimitReached):
            await _admit(monkeypatch, context)

        async with sessions() as session:
            phases = (await session.execute(sa.text("SELECT phase FROM provider_attempt_evidence"))).scalars().all()
        assert phases == ["rejected"]
        assert (await authority.read(fence)).reserved_usd == 0


async def test_provider_rejected_batch_releases_its_admitted_hold(monkeypatch):
    from framework.budget import funder_runtime

    monkeypatch.setattr(config, "AGENTFLOW_CHAT_BUDGET_ENFORCEMENT_ENABLED", True)
    async with recovery_stack(monkeypatch) as (sessions, _database, context, fence, authority):
        monkeypatch.setattr(config.settings, "ENVIRONMENT", "test")
        monkeypatch.setattr(funder_runtime, "_authority", authority)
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
