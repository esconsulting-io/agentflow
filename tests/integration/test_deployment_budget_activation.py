"""Normal deployment must activate tenant funding without erasing saved costs."""

from dataclasses import replace
from decimal import Decimal
import uuid

import pytest
import sqlalchemy as sa

from framework.budget.funder_authority import AuthorityUnavailable
from framework.budget.identity import canonical_budget_subject_key
from framework.budget.providers import tenant_budget_context
from tests.integration.test_funder_cutover import cutover_stack, historical_event

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


@pytest.mark.parametrize("entrypoint", ["deployment", "worker"])
async def test_activation_retires_only_proven_rejected_delivery_and_is_repeatable(monkeypatch, entrypoint):
    from config import settings as config
    from framework.billing.attempt_evidence import transition_attempt_in_session
    from framework.budget import funder_enrollment
    from framework.budget.deployment_activation import activate_tenant_budget, inspect_tenant_activation
    from framework.services.outbox_service import enqueue_outbox_in_session
    from tests.integration.test_funder_admission import prepared
    from tests.integration.test_rejected_admission_usage import install_archive, synthetic_payload

    monkeypatch.setattr(config.settings, "ENVIRONMENT", "test")
    async with cutover_stack(monkeypatch) as (sessions, database, _, _, authority):
        await install_archive(database)
        context = tenant_budget_context("budget-disposable")
        attempt = await prepared(context, dispatchable=False)
        payload = synthetic_payload(attempt, error_type="BudgetLimitReached")
        async with sessions() as session:
            await transition_attempt_in_session(
                session,
                attempt_id=attempt.attempt_id,
                tenant_id=attempt.tenant_id,
                usage_event_key=attempt.usage_event_key,
                phase="rejected",
                payload={"reason": "admission_did_not_authorize_dispatch"},
            )
            await enqueue_outbox_in_session(session, "record_llm_usage", payload)
            await session.execute(sa.text("UPDATE persistence_outbox SET attempts=1,next_retry_at='infinity'"))
            await session.commit()
        # Inspection stays read-only. Mutation belongs to deployment/worker recovery.
        with pytest.raises(AuthorityUnavailable, match="Pending tenant accounting"):
            await inspect_tenant_activation(sessions, environment="test", context=context)

        async def resolve(**kwargs):
            return context

        monkeypatch.setattr(funder_enrollment, "resolve_budget_primary_context", resolve)

        async def activate():
            if entrypoint == "worker":
                return await funder_enrollment.reconcile_missing_tenant_budget(sessions, authority)
            return await activate_tenant_budget(
                sessions, authority, environment="test", writers_quiesced=True, actor="qa", context=context
            )

        await activate()
        await activate()
        async with sessions() as session:
            assert await session.scalar(sa.text("SELECT count(*) FROM persistence_outbox")) == 0
            assert await session.scalar(sa.text("SELECT payload FROM rejected_admission_usage_archive")) == payload
            assert await session.scalar(sa.text("SELECT count(*) FROM llm_usage_events")) == 0
            assert await session.scalar(sa.text("SELECT status FROM funder_authorities")) == "active"
            assert await session.scalar(sa.text("SELECT count(*) FROM funder_rebuild_runs")) == 1
        fence, _ = await inspect_tenant_activation(sessions, environment="test", context=context)
        state = await authority.read(fence)
        assert state.settled_usd == 0
        assert state.reserved_usd == 0
        keys = [key async for key in authority.redis.scan_iter(match=f"{fence.prefix}:*")]
        if keys:
            await authority.redis.delete(*keys)


@pytest.mark.parametrize("failure", ["tokens", "archive_rollback"])
async def test_activation_retirement_preserves_uncertain_or_uncommitted_deliveries(monkeypatch, failure):
    from framework.billing.attempt_evidence import transition_attempt_in_session
    from framework.budget import deployment_activation
    from framework.services.outbox_service import enqueue_outbox_in_session
    from tests.integration.test_funder_admission import prepared
    from tests.integration.test_rejected_admission_usage import install_archive, synthetic_payload

    async with cutover_stack(monkeypatch) as (sessions, database, _, _, _):
        await install_archive(database)
        context = tenant_budget_context("budget-disposable")
        attempt = await prepared(context, dispatchable=False)
        payload = synthetic_payload(
            attempt, error_type="BudgetLimitReached", **({"input_tokens": 1} if failure == "tokens" else {})
        )
        async with sessions() as session:
            await transition_attempt_in_session(
                session,
                attempt_id=attempt.attempt_id,
                tenant_id=attempt.tenant_id,
                usage_event_key=attempt.usage_event_key,
                phase="rejected",
                payload={"reason": "admission_did_not_authorize_dispatch"},
            )
            await enqueue_outbox_in_session(session, "record_llm_usage", payload)
            await session.commit()
        if failure == "archive_rollback":
            original = deployment_activation.archive_rejected_admission_usage

            async def fail_after_archive(*args):
                assert await original(*args)
                raise RuntimeError("injected rollback")

            monkeypatch.setattr(deployment_activation, "archive_rejected_admission_usage", fail_after_archive)
            with pytest.raises(RuntimeError, match="injected rollback"):
                await deployment_activation.retire_rejected_activation_deliveries(sessions, context=context)
        else:
            assert await deployment_activation.retire_rejected_activation_deliveries(sessions, context=context) == 0
        async with sessions() as session:
            assert await session.scalar(sa.text("SELECT count(*) FROM persistence_outbox")) == 1
            assert await session.scalar(sa.text("SELECT count(*) FROM rejected_admission_usage_archive")) == 0
            assert await session.scalar(sa.text("SELECT count(*) FROM llm_usage_events")) == 0
        with pytest.raises(AuthorityUnavailable, match="Pending tenant accounting"):
            await deployment_activation.inspect_tenant_activation(sessions, environment="test", context=context)


async def test_deployment_recovery_role_provisioning_is_idempotent(monkeypatch):
    from framework.budget.deployment_activation import provision_deployment_recovery_role

    async with cutover_stack(monkeypatch) as (sessions, _, _, _, _):
        await provision_deployment_recovery_role(sessions)
        await provision_deployment_recovery_role(sessions)
        async with sessions() as session:
            assert await session.scalar(
                sa.text("SELECT pg_has_role(session_user, 'agentflow_budget_recovery', 'MEMBER')")
            )
            assert await session.scalar(sa.text("SELECT count(*) FROM funder_authorities")) == 0


@pytest.mark.parametrize("writers_quiesced", [True, False])
async def test_deployment_activates_saved_tenant_budget_preserving_unscoped_history_and_rerun(
    monkeypatch, writers_quiesced
):
    from framework.budget.deployment_activation import activate_tenant_budget

    async with cutover_stack(monkeypatch) as (sessions, database, _, fence, authority):
        tenant = tenant_budget_context("budget-disposable")
        fence = replace(fence, subject_key=canonical_budget_subject_key(tenant))
        event_id = await historical_event(sessions, fence, "0.63")
        async with sessions() as session:
            await session.execute(
                sa.text("UPDATE llm_usage_events SET budget_subject_key=NULL WHERE id=:id"), {"id": event_id}
            )
            await session.commit()
            before = await session.scalar(sa.text("SELECT to_jsonb(u) FROM llm_usage_events u"))
        try:
            first = await activate_tenant_budget(
                sessions,
                authority,
                environment="test",
                writers_quiesced=writers_quiesced,
                allow_live_legacy_writers=not writers_quiesced,
                actor="deployment-test",
            )
            state = await authority.read(first)
            assert state.settled_usd == Decimal("0.63")
            assert state.reserved_usd == 0
            assert first.cap_usd == Decimal("100")
            second = await activate_tenant_budget(
                sessions,
                authority,
                environment="test",
                writers_quiesced=writers_quiesced,
                allow_live_legacy_writers=not writers_quiesced,
                actor="deployment-test",
            )
            assert second == first
            assert database.pool.checkedout() == 0
            async with sessions() as session:
                assert await session.scalar(sa.text("SELECT count(*) FROM funder_authorities")) == 1
                assert await session.scalar(sa.text("SELECT count(*) FROM funder_rebuild_runs")) == 1
                assert await session.scalar(sa.text("SELECT to_jsonb(u) FROM llm_usage_events u")) == before
        finally:
            keys = [key async for key in authority.redis.scan_iter(match=f"{fence.prefix}:*")]
            if keys:
                await authority.redis.delete(*keys)


async def test_deployment_refuses_activation_without_stopped_writers(monkeypatch):
    from framework.budget.deployment_activation import activate_tenant_budget

    async with cutover_stack(monkeypatch) as (sessions, _, _, _, authority):
        with pytest.raises(AuthorityUnavailable, match="stopped writers"):
            await activate_tenant_budget(
                sessions, authority, environment="test", writers_quiesced=False, actor="deployment-test"
            )
        async with sessions() as session:
            assert await session.scalar(sa.text("SELECT count(*) FROM funder_authorities")) == 0


async def test_deployment_never_accepts_live_legacy_writers_in_production(monkeypatch):
    from framework.budget.deployment_activation import activate_tenant_budget

    async with cutover_stack(monkeypatch) as (sessions, _, _, _, authority):
        with pytest.raises(AuthorityUnavailable, match="restricted to development"):
            await activate_tenant_budget(
                sessions,
                authority,
                environment="production",
                writers_quiesced=False,
                allow_live_legacy_writers=True,
                actor="deployment-test",
            )
        async with sessions() as session:
            assert await session.scalar(sa.text("SELECT count(*) FROM funder_authorities")) == 0


async def test_interrupted_deployment_resumes_retained_tenant_activation(monkeypatch):
    from framework.budget import funder_rebuild
    from framework.budget.deployment_activation import activate_tenant_budget

    async with cutover_stack(monkeypatch) as (sessions, _, _, fence, authority):
        fence = replace(fence, subject_key=canonical_budget_subject_key(tenant_budget_context("budget-disposable")))
        await historical_event(sessions, fence, "1.25")

        async def interrupted(*args, **kwargs):
            raise RuntimeError("simulated termination before Redis reconstruction")

        try:
            with monkeypatch.context() as patch:
                patch.setattr(funder_rebuild, "rebuild_funder", interrupted)
                with pytest.raises(RuntimeError, match="simulated termination"):
                    await activate_tenant_budget(
                        sessions, authority, environment="test", writers_quiesced=True, actor="deployment-test"
                    )
            async with sessions() as session:
                assert await session.scalar(sa.text("SELECT status FROM funder_authorities")) == "rebuilding"
            target = await activate_tenant_budget(
                sessions, authority, environment="test", writers_quiesced=True, actor="deployment-test"
            )
            assert (await authority.read(target)).settled_usd == Decimal("1.25")
            async with sessions() as session:
                assert await session.scalar(sa.text("SELECT count(*) FROM funder_authorities")) == 1
                assert await session.scalar(sa.text("SELECT count(*) FROM llm_usage_events")) == 1
        finally:
            keys = [key async for key in authority.redis.scan_iter(match=f"{fence.prefix}:*")]
            if keys:
                await authority.redis.delete(*keys)


async def test_unresolved_outbox_prevents_activation_without_deleting_accounting(monkeypatch):
    from framework.budget.deployment_activation import activate_tenant_budget

    async with cutover_stack(monkeypatch) as (sessions, _, _, _, authority):
        async with sessions() as session:
            await session.execute(
                sa.text("INSERT INTO persistence_outbox(handler,payload) VALUES('record_llm_usage','{}')")
            )
            await session.commit()
        with pytest.raises(AuthorityUnavailable, match="Pending tenant accounting blocks activation"):
            await activate_tenant_budget(
                sessions, authority, environment="test", writers_quiesced=True, actor="deployment-test"
            )
        async with sessions() as session:
            assert await session.scalar(sa.text("SELECT count(*) FROM funder_authorities")) == 0
            assert await session.scalar(sa.text("SELECT count(*) FROM persistence_outbox")) == 1


async def test_unscoped_unknown_provider_attempt_blocks_first_tenant_activation(monkeypatch):
    from framework.budget.deployment_activation import activate_tenant_budget

    async with cutover_stack(monkeypatch) as (sessions, _, _, fence, authority):
        fence = replace(fence, subject_key=canonical_budget_subject_key(tenant_budget_context("budget-disposable")))
        attempt = uuid.uuid4()
        async with sessions() as session:
            await session.execute(
                sa.text("""INSERT INTO provider_attempt_evidence(attempt_id,tenant_name,usage_event_key,
                    created_at,phase,provider,model_name,budget_period_start,evidence,evidence_digest)
                    VALUES(:id,'budget-disposable',:key,now(),'unknown','openai','historical-model',:period,'{}',:digest)"""),
                {"id": attempt, "key": str(attempt), "period": fence.period_start, "digest": "b" * 64},
            )
            await session.commit()
        try:
            with pytest.raises(AuthorityUnavailable, match="Historical provider outcomes remain unresolved"):
                await activate_tenant_budget(
                    sessions, authority, environment="test", writers_quiesced=True, actor="deployment-test"
                )
            async with sessions() as session:
                assert await session.scalar(sa.text("SELECT count(*) FROM funder_authorities")) == 0
                assert await session.scalar(sa.text("SELECT phase FROM provider_attempt_evidence")) == "unknown"
        finally:
            keys = [key async for key in authority.redis.scan_iter(match=f"{fence.prefix}:*")]
            if keys:
                await authority.redis.delete(*keys)


async def test_activation_resumes_when_database_committed_before_redis_open(monkeypatch):
    from framework.budget import funder_rebuild
    from framework.budget.deployment_activation import activate_tenant_budget

    async with cutover_stack(monkeypatch) as (sessions, _, _, fence, authority):
        fence = replace(fence, subject_key=canonical_budget_subject_key(tenant_budget_context("budget-disposable")))
        await historical_event(sessions, fence, "2.50")
        execute = funder_rebuild._run_script

        async def lost_open(authority, script, keys, args):
            if script == funder_rebuild._OPEN:
                raise AuthorityUnavailable("simulated lost Redis open")
            return await execute(authority, script, keys, args)

        try:
            with monkeypatch.context() as patch:
                patch.setattr(funder_rebuild, "_run_script", lost_open)
                with pytest.raises(AuthorityUnavailable, match="simulated lost Redis open"):
                    await activate_tenant_budget(
                        sessions, authority, environment="test", writers_quiesced=True, actor="deployment-test"
                    )
            async with sessions() as session:
                generation = await session.scalar(
                    sa.text("SELECT generation FROM funder_authorities WHERE status='active'")
                )
            resumed = await activate_tenant_budget(
                sessions, authority, environment="test", writers_quiesced=True, actor="deployment-test"
            )
            assert resumed.generation == generation
            assert (await authority.read(resumed)).settled_usd == Decimal("2.50")
            async with sessions() as session:
                assert await session.scalar(sa.text("SELECT count(*) FROM funder_rebuild_runs")) == 1
        finally:
            keys = [key async for key in authority.redis.scan_iter(match=f"{fence.prefix}:*")]
            if keys:
                await authority.redis.delete(*keys)
