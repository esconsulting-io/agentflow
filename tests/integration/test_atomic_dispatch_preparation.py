"""New dispatches publish their intent and enrollment in one transaction before Redis."""

from datetime import datetime, timezone
from decimal import Decimal
import uuid

import pytest
import sqlalchemy as sa

from agentflow_core.budget import funder_admission
from agentflow_core.budget.attempt_funding import AttemptFundingEvidence
from agentflow_core.budget.funder_authority import AuthorityUnavailable
from agentflow_core.budget.provider_dispatch_attempt import observe_provider_dispatch_attempts
from tests.fixtures.provider_prices import captured_chat_price_snapshot
from tests.integration.test_funder_recovery import recovery_stack

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


def dispatch_evidence(context):
    funding = AttemptFundingEvidence(
        tenant_id="budget-disposable",
        context=context,
        captured_at=datetime.now(timezone.utc),
        user_id=None,
        principal_type="system",
    )
    return {
        "funding": funding.model_dump(mode="json", by_alias=True),
        "provider": "openai",
        "model_name": "openai/gpt-5.4-mini",
        "operation": "chat_completion",
        "installation_id": None,
        "billing_scope_id": "local-development",
        "credential_version_id": "local-development",
        "principal_type": "system",
        "request_digest": "a" * 64,
        "price_snapshot": captured_chat_price_snapshot(ceiling="1").to_payload(),
    }


async def test_new_dispatch_commits_enrollment_with_one_checkout_before_redis(monkeypatch):
    async with recovery_stack(monkeypatch) as (sessions, database, context, fence, authority):
        key = uuid.uuid4().hex
        before_reserve = True
        preparation_checkouts = []
        real_reserve = authority.reserve

        def checkout(*_args):
            if before_reserve:
                preparation_checkouts.append(1)

        async def reserve(observed_fence, attempt_id, digest, amount):
            nonlocal before_reserve
            assert len(preparation_checkouts) == 1
            assert database.pool.checkedout() == 0
            before_reserve = False
            # Another transaction sees both records before Redis permission can be granted.
            async with sessions() as session:
                row = (
                    await session.execute(
                        sa.text(
                            "SELECT p.phase, b.attempt_id FROM provider_attempt_evidence p "
                            "JOIN funder_attempt_bindings b USING(attempt_id) WHERE p.usage_event_key=:key"
                        ),
                        {"key": key},
                    )
                ).one()
                assert row == ("pre_dispatch", attempt_id)
            return await real_reserve(observed_fence, attempt_id, digest, amount)

        monkeypatch.setattr(authority, "reserve", reserve)
        sa.event.listen(database.sync_engine, "checkout", checkout)
        try:
            with observe_provider_dispatch_attempts() as observed:
                attempt = await funder_admission.prepare_and_admit_provider_attempt(
                    sessions,
                    authority,
                    tenant_id="budget-disposable",
                    usage_event_key=key,
                    dispatch_evidence=dispatch_evidence(context),
                )
            assert observed == [attempt]
        finally:
            sa.event.remove(database.sync_engine, "checkout", checkout)
        assert preparation_checkouts == [1]
        async with sessions() as session:
            assert (
                await session.scalar(
                    sa.text("SELECT phase FROM provider_attempt_evidence WHERE usage_event_key=:key"), {"key": key}
                )
                == "dispatchable"
            )
        state = await authority.read(fence)
        assert (state.settled_usd, state.reserved_usd, state.active_attempts) == (0, Decimal("1"), 1)


async def test_failed_preparation_rolls_back_intent_binding_and_observer_without_reserving(monkeypatch):
    async with recovery_stack(monkeypatch) as (sessions, _, context, fence, authority):
        key = uuid.uuid4().hex
        enroll = funder_admission.enroll_locked_funder_attempt_in_session

        async def fail_after_enrollment(*args):
            await enroll(*args)
            raise AuthorityUnavailable("Injected failure before the preparation commit")

        async def forbidden_reserve(*_args):
            raise AssertionError("An uncommitted intent reached Redis admission")

        monkeypatch.setattr(funder_admission, "enroll_locked_funder_attempt_in_session", fail_after_enrollment)
        monkeypatch.setattr(authority, "reserve", forbidden_reserve)
        with (
            observe_provider_dispatch_attempts() as observed,
            pytest.raises(AuthorityUnavailable, match="Injected failure before the preparation commit"),
        ):
            await funder_admission.prepare_and_admit_provider_attempt(
                sessions,
                authority,
                tenant_id="budget-disposable",
                usage_event_key=key,
                dispatch_evidence=dispatch_evidence(context),
            )
        assert observed == []
        async with sessions() as session:
            assert (
                await session.scalar(
                    sa.text("SELECT count(*) FROM provider_attempt_evidence WHERE usage_event_key=:key"), {"key": key}
                )
                == 0
            )
            assert await session.scalar(sa.text("SELECT count(*) FROM funder_attempt_bindings")) == 0
        state = await authority.read(fence)
        assert (state.settled_usd, state.reserved_usd, state.active_attempts) == (0, 0, 0)
