"""Provider dispatch admission binds every call to a durable funder before it may reach the provider."""

from dataclasses import replace
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock
import uuid

import pytest
import sqlalchemy as sa

from agentflow_core.budget.funder_delivery import deliver_funder_events
from agentflow_core.llm import litellm_service as llm
from agentflow_core.llm.billing import dispatch_admission
from agentflow_core.llm.providers import litellm_transport
from tests.integration.test_durable_attempt_evidence import record
from tests.integration.test_funder_recovery import recovery_stack

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


@pytest.mark.parametrize("operation", ["chat_completion", "responses_api", "embedding"])
async def test_missing_authority_never_dispatches(monkeypatch, operation):
    from agentflow_core.budget import funder_admission, funder_runtime
    from agentflow_core.context.usage import LLMUsageContext
    from agentflow_core.llm.billing import dispatch_admission
    from tests.component.llm.test_litellm_service_core import _local_charge_plan
    from tests.fixtures.provider_prices import captured_chat_price_snapshot

    async with recovery_stack(monkeypatch) as (sessions, _, context, _, authority):
        logger = MagicMock()
        dispatch_logger = MagicMock()
        monkeypatch.setattr(funder_admission, "logger", logger)
        monkeypatch.setattr(dispatch_admission, "logger", dispatch_logger)
        monkeypatch.setattr(funder_runtime.funder_runtime, "authority", authority)
        monkeypatch.setattr(litellm_transport.litellm, "token_counter", lambda **_: 1000)
        from agentflow_core.budget import funder_first_use

        monkeypatch.setattr(
            funder_first_use,
            "ensure_runtime_fence",
            AsyncMock(side_effect=funder_runtime.AuthorityNotEnrolled("not enrolled")),
        )
        # Use a real unenrolled funder rather than replacing the old preflight helper:
        # both preflight and atomic-in-session fence reads must refuse before committing intent.
        context = context.model_copy(
            update={"funder_subject": context.funder_subject.model_copy(update={"subject_id": uuid.uuid4().hex})}
        )
        kwargs = {
            "tenant_id": "budget-disposable",
            "model": "openai/gpt-5.4-mini",
            "usage_event_key": uuid.uuid4().hex,
            "price_snapshot": captured_chat_price_snapshot(),
            "charge_plan": replace(
                _local_charge_plan("openai/gpt-5.4-mini"),
                billing_scope_id="local-development",
                credential_version_id="local-development",
            ),
            "context": LLMUsageContext(budget_context=context),
            "operation": operation,
            "request_params": {"messages": [{"role": "user", "content": "hello"}], "max_tokens": 100},
        }
        with pytest.raises(llm.BudgetEnforcementUnavailable, match="not enrolled"):
            await dispatch_admission.arm_provider_dispatch_accounting(**kwargs)
        async with sessions() as session:
            assert await session.scalar(sa.text("SELECT count(*) FROM provider_attempt_evidence")) == 0
        events = {call.kwargs["event"]: call.kwargs["data"] for call in dispatch_logger.method_calls}
        for event in ("chat_budget_admission_started", "chat_budget_admission_blocked"):
            assert events[event]["operation"] == operation
            assert events[event]["usage_event_key"] == kwargs["usage_event_key"]
            assert events[event]["tenant_id"] == "budget-disposable"
        assert "chat_budget_dispatch_permitted" not in events


async def test_zero_priced_chat_binds_without_forcing_authority_rebuild(monkeypatch):
    from agentflow_core.budget import funder_runtime
    from agentflow_core.config import settings as config
    from agentflow_core.context.usage import LLMUsageContext
    from tests.component.llm.test_litellm_service_core import _local_charge_plan
    from tests.fixtures.provider_prices import captured_chat_price_snapshot

    monkeypatch.setattr(config.settings, "ENVIRONMENT", "test")
    async with recovery_stack(monkeypatch) as (sessions, _, context, fence, authority):
        monkeypatch.setattr(funder_runtime.funder_runtime, "authority", authority)
        monkeypatch.setattr(litellm_transport.litellm, "token_counter", lambda **_: 1000)
        free = captured_chat_price_snapshot()
        free = replace(free, rates=tuple(replace(rate, unit_price=Decimal(0)) for rate in free.rates))
        async with sessions() as session:
            baseline = (
                await session.execute(sa.text("SELECT generation, status, opening_revision FROM funder_authorities"))
            ).one()

        attempt = await dispatch_admission.arm_provider_dispatch_accounting(
            tenant_id="budget-disposable",
            model="openai/gpt-5.4-mini",
            usage_event_key=uuid.uuid4().hex,
            operation="chat_completion",
            charge_plan=replace(
                _local_charge_plan("openai/gpt-5.4-mini"),
                billing_scope_id="local-development",
                credential_version_id="local-development",
            ),
            price_snapshot=free,
            request_params={"messages": [{"role": "user", "content": "hello"}], "max_output_tokens": 500},
            context=LLMUsageContext(budget_context=context),
        )

        state = await authority.read(fence)
        assert (state.reserved_usd, state.active_attempts) == (0, 1)
        async with sessions() as session:
            assert (
                await session.execute(sa.text("SELECT generation, status, opening_revision FROM funder_authorities"))
            ).one() == baseline
            assert await session.scalar(
                sa.text("SELECT ceiling_usd FROM funder_attempt_bindings WHERE attempt_id=:id"),
                {"id": uuid.UUID(attempt.attempt_id)},
            ) == Decimal(0)
        await record(attempt)
        state = await authority.read(fence)
        assert (state.settled_usd, state.reserved_usd, state.active_attempts) == (Decimal("0.25"), 0, 0)
        assert await deliver_funder_events(sessions, authority, tenant_id=attempt.tenant_id) == 0


async def test_xai_responses_turn_binds_a_catalog_estimate_without_forcing_authority_rebuild(monkeypatch):
    from agentflow_core.budget import funder_runtime
    from agentflow_core.config import settings as config
    from agentflow_core.context.usage import LLMUsageContext
    from tests.component.llm.test_litellm_service_core import _local_charge_plan

    model = "xai/grok-4-1-fast-non-reasoning"
    monkeypatch.setattr(config.settings, "ENVIRONMENT", "test")
    async with recovery_stack(monkeypatch) as (sessions, _, context, fence, authority):
        monkeypatch.setattr(funder_runtime.funder_runtime, "authority", authority)
        monkeypatch.setattr(litellm_transport.litellm, "token_counter", lambda **_: 1000)
        async with sessions() as session:
            baseline = (
                await session.execute(sa.text("SELECT generation, status, opening_revision FROM funder_authorities"))
            ).one()

        # MainAgent dispatches xAI through the Responses API; the receipt-priced
        # plan has no rate card, so the hold comes from the catalog estimate.
        attempt = await dispatch_admission.arm_provider_dispatch_accounting(
            tenant_id="budget-disposable",
            model=model,
            usage_event_key=uuid.uuid4().hex,
            operation="responses_api",
            charge_plan=replace(
                _local_charge_plan(model),
                billing_scope_id="local-development",
                credential_version_id="local-development",
                request_dimensions={"service_tier": "default"},
            ),
            price_snapshot=None,
            request_params={"messages": [{"role": "user", "content": "hello"}], "max_output_tokens": 500},
            context=LLMUsageContext(budget_context=context),
        )

        state = await authority.read(fence)
        assert state.active_attempts == 1 and state.reserved_usd > 0
        async with sessions() as session:
            assert (
                await session.execute(sa.text("SELECT generation, status, opening_revision FROM funder_authorities"))
            ).one() == baseline
            assert (
                await session.scalar(
                    sa.text("SELECT ceiling_usd FROM funder_attempt_bindings WHERE attempt_id=:id"),
                    {"id": uuid.UUID(attempt.attempt_id)},
                )
                == state.reserved_usd
            )
