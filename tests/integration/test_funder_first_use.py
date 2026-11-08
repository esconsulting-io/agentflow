"""First chat opens only its funding pool; existing money is never reset."""

import asyncio
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import Mock
import uuid

import pytest
import sqlalchemy as sa

from config import settings as config
from framework.billing.llm_usage_outbox import LlmUsageOutboxPayload
from framework.billing.llm_usage_writer import insert_llm_usage_event_in_session
from framework.budget import funder_runtime
from framework.budget.funder_authority import AuthorityUnavailable
from framework.budget.funder_delivery import deliver_funder_events, fence_from_row
from framework.budget.identity import canonical_budget_subject_key
from framework.llm import litellm_service as llm
from framework.observability.usage_context import LLMUsageContext
from tests.integration.test_durable_attempt_evidence import record, scope
from tests.integration.test_funder_cutover import historical_event
from tests.integration.test_funder_recovery import recovery_stack
from tests.unit.framework.billing.test_provider_dispatch_attempt import _price_snapshot

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


@pytest.mark.parametrize("state", ["dirty", "expired", "no_lease", "worker_owned", "initializing"])
async def test_epoch_zero_recovery_does_not_enter_first_use(monkeypatch, state):
    from framework.budget import funder_first_use

    monkeypatch.setattr(config.settings, "ENVIRONMENT", "test")
    async with recovery_stack(monkeypatch) as (sessions, _, _, _, authority):
        context = scope(uuid.uuid4().hex, independent=True)
        instant = datetime.now(timezone.utc)
        fence = await funder_first_use.ensure_runtime_fence(sessions, authority, context=context, instant=instant)
        try:
            async with sessions() as session:
                await session.execute(
                    sa.text("""UPDATE funder_authorities SET status='rebuilding', legacy_dirty=:dirty,
                        lease_until=CASE WHEN :no_lease THEN NULL
                            WHEN :expired THEN now()-interval '1 second' ELSE now()+interval '1 minute' END,
                        lease_token=:token WHERE subject_key=:subject AND epoch=0"""),
                    {
                        "dirty": state == "dirty",
                        "no_lease": state == "no_lease",
                        "expired": state == "expired",
                        "token": uuid.uuid4() if state == "worker_owned" else None,
                        "subject": fence.subject_key,
                    },
                )
                await session.commit()
            if state == "initializing":
                with pytest.raises(funder_runtime.AuthorityInitializing, match="first-use initialization is pending"):
                    await funder_runtime.load_runtime_fence(sessions, context=context, instant=instant)
            else:
                lock = Mock(side_effect=AssertionError("Recovery must not acquire the first-use lock"))
                logger = Mock()
                monkeypatch.setattr(authority.redis, "lock", lock)
                monkeypatch.setattr(funder_first_use, "get_logger", lambda: logger)
                with pytest.raises(AuthorityUnavailable, match="awaiting cutover or recovery") as error:
                    await funder_first_use.ensure_runtime_fence(sessions, authority, context=context, instant=instant)
                assert type(error.value) is AuthorityUnavailable
                lock.assert_not_called()
                assert logger.mock_calls == []
        finally:
            await authority.redis.delete(fence.state_key)


@pytest.mark.parametrize("period_kind", ["prior", "prior_timestamp", "current", "current_timestamp", "unknown"])
async def test_first_use_outbox_guard_respects_accounting_period(monkeypatch, period_kind):
    from framework.budget.funder_first_use import ensure_runtime_fence

    monkeypatch.setattr(config.settings, "ENVIRONMENT", "test")
    instant = datetime.now(timezone.utc)
    current = instant.date().replace(day=1)
    prior = (current - timedelta(days=1)).replace(day=1)
    period = {"prior": prior, "current": current}.get(period_kind)
    usage_time = {
        "prior": instant,  # Captured period wins over delivery/usage timestamp.
        "prior_timestamp": datetime.combine(prior, datetime.min.time(), tzinfo=timezone.utc),
        "current_timestamp": instant,
    }.get(period_kind)
    async with recovery_stack(monkeypatch) as (sessions, _, _, _, authority):
        context = scope(uuid.uuid4().hex, independent=True)
        subject = canonical_budget_subject_key(context)
        async with sessions() as session:
            await session.execute(
                sa.text("""INSERT INTO persistence_outbox
                    (handler, payload, usage_budget_subject_key, usage_budget_period_start, usage_created_at)
                    VALUES ('record_llm_usage', '{}', :subject, :period, :created)"""),
                {"subject": subject, "period": period, "created": usage_time},
            )
            await session.commit()
        if period_kind in {"prior", "prior_timestamp"}:
            fence = await ensure_runtime_fence(sessions, authority, context=context, instant=instant)
            try:
                assert fence.period_start == current
                assert (await authority.read(fence)).settled_usd == 0
                # Active epoch-zero pools must not be misreported as pending.
                assert await funder_runtime.load_runtime_fence(sessions, context=context, instant=instant) == fence
            finally:
                await authority.redis.delete(fence.state_key)
        else:
            with pytest.raises(AuthorityUnavailable, match="Existing accounting requires recovery"):
                await ensure_runtime_fence(sessions, authority, context=context, instant=instant)
            async with sessions() as session:
                assert (
                    await session.scalar(
                        sa.text("SELECT count(*) FROM funder_authorities WHERE subject_key=:subject"),
                        {"subject": subject},
                    )
                    == 0
                )
        async with sessions() as session:
            assert await session.scalar(sa.text("SELECT count(*) FROM persistence_outbox")) == 1


async def test_first_use_policy_lock_serializes_admin_cap_edit(monkeypatch):
    import importlib

    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    from framework.budget import funder_first_use
    from framework.budget.funder_authority import FunderFence
    from framework.budget.identity import TenantShardIdentity
    from framework.budget.policy import BudgetPolicyDocument
    from framework.budget.policy_initialization import initialize_budget_policies_in_session
    from framework.budget.policy_store import (
        BudgetPolicyConflictError,
        BudgetPolicyNotProvisionedError,
        append_budget_policy_version_in_session,
        get_active_budget_policy_in_session,
    )
    from framework.extensions.budget_context import (
        register_budget_policy_template_default,
        restore_budget_contributions,
        snapshot_budget_contributions,
    )
    from tests.integration.test_funder_cutover import cutover_stack

    monkeypatch.setattr(config.settings, "ENVIRONMENT", "test")
    template_id = "race-" + uuid.uuid4().hex
    default_document = BudgetPolicyDocument(monthly_cap_usd=Decimal("40"), user_budget_enabled=False)
    context = scope(uuid.uuid4().hex, independent=True).model_copy(update={"policy_template_id": template_id})
    instant = datetime.now(timezone.utc)
    contributions = snapshot_budget_contributions()
    missing_seen = asyncio.Event()
    policy_ready = asyncio.Event()
    policy_read = asyncio.Event()
    release_first_use = asyncio.Event()
    first_use_task = None
    admin_task = None
    subject = canonical_budget_subject_key(context)
    try:
        register_budget_policy_template_default(template_id, default_document)
        async with cutover_stack(monkeypatch) as (sessions, database, _, _, _):
            async with database.begin() as conn:

                def upgrade_audit(sync):
                    with Operations.context(MigrationContext.configure(sync)):
                        importlib.import_module("migrations.versions.0214_budget_change_audit").upgrade()

                await conn.run_sync(upgrade_audit)
            original_get = funder_first_use.get_active_budget_policy_in_session
            first_use_pid = None

            async def pause_after_policy_read(session, *, policy_id):
                nonlocal first_use_pid
                try:
                    policy = await original_get(session, policy_id=policy_id)
                except BudgetPolicyNotProvisionedError:
                    missing_seen.set()
                    await policy_ready.wait()
                    raise
                if policy_id == template_id and not policy_read.is_set():
                    first_use_pid = await session.scalar(sa.text("SELECT pg_backend_pid()"))
                    policy_read.set()
                    await release_first_use.wait()
                return policy

            monkeypatch.setattr(funder_first_use, "get_active_budget_policy_in_session", pause_after_policy_read)
            identity = FunderFence(
                TenantShardIdentity.from_tenant_database(environment="test", tenant_database="es268-disposable"),
                subject,
                instant.date().replace(day=1),
                uuid.uuid4(),
                "0" * 64,
                Decimal(0),
            )
            first_use_task = asyncio.create_task(
                funder_first_use._create_empty_pool(sessions, identity, context=context, tenant="es268-disposable")
            )
            try:
                async with asyncio.timeout(5):
                    await missing_seen.wait()
                async with sessions() as session:
                    await initialize_budget_policies_in_session(session, ((template_id, default_document),))
                    await session.commit()
                policy_ready.set()
                async with asyncio.timeout(5):
                    await policy_read.wait()
                assert first_use_pid is not None

                admin_started = asyncio.Event()
                admin_pid = None

                async def edit_cap():
                    nonlocal admin_pid
                    async with sessions() as session:
                        admin_pid = await session.scalar(sa.text("SELECT pg_backend_pid()"))
                        admin_started.set()
                        policy = await append_budget_policy_version_in_session(
                            session,
                            policy_id=template_id,
                            document=BudgetPolicyDocument(monthly_cap_usd=Decimal("5"), user_budget_enabled=False),
                            expected_lock_version=1,
                            updated_by_user_id="qa-admin",
                        )
                        await session.commit()
                        return policy

                admin_task = asyncio.create_task(edit_cap())
                async with asyncio.timeout(5):
                    await admin_started.wait()
                async with sessions() as observer, asyncio.timeout(5):
                    while True:
                        blocked = await observer.scalar(
                            sa.text("SELECT :blocker = ANY(pg_blocking_pids(:pid))"),
                            {"blocker": first_use_pid, "pid": admin_pid},
                        )
                        if blocked:
                            break
                        if admin_task.done():
                            pytest.fail("Admin cap edit committed before first-use released its policy lock")

                release_first_use.set()
                fence = await asyncio.wait_for(first_use_task, timeout=10)
                assert fence.cap_usd == Decimal("40")
                with pytest.raises(BudgetPolicyConflictError, match="recovering; retry the policy edit"):
                    await admin_task
                async with sessions() as session:
                    policy = await get_active_budget_policy_in_session(session, policy_id=template_id)
                    assert policy.version == 1
                    assert policy.document.monthly_cap_usd == Decimal("40")
                    row = (
                        (
                            await session.execute(
                                sa.text("SELECT status,cap_usd FROM funder_authorities WHERE subject_key=:subject"),
                                {"subject": subject},
                            )
                        )
                        .mappings()
                        .one()
                    )
                    assert row["status"] == "rebuilding"
                    assert row["cap_usd"] == Decimal("40")
            finally:
                policy_ready.set()
                release_first_use.set()
                tasks = [task for task in (first_use_task, admin_task) if task is not None]
                if tasks:
                    await asyncio.gather(*tasks, return_exceptions=True)
    finally:
        restore_budget_contributions(contributions)


async def test_interrupted_initialization_is_recovered_by_worker(monkeypatch):
    from datetime import datetime, timezone

    from redis.exceptions import ConnectionError

    from framework.budget import funder_first_use
    from framework.budget.funder_reconciliation import reconcile_due_funders

    monkeypatch.setattr(config.settings, "ENVIRONMENT", "test")
    async with recovery_stack(monkeypatch) as (sessions, _, _, _, authority):
        context = scope(uuid.uuid4().hex, independent=True)
        original_eval = authority.redis.eval

        async def lost_reply(script, *args):
            result = await original_eval(script, *args)
            if script == funder_first_use._OPEN_EMPTY:
                raise ConnectionError("lost initialization reply")
            return result

        monkeypatch.setattr(authority.redis, "eval", lost_reply)
        with pytest.raises(AuthorityUnavailable):
            await funder_first_use.ensure_runtime_fence(
                sessions, authority, context=context, instant=datetime.now(timezone.utc)
            )
        monkeypatch.setattr(authority.redis, "eval", original_eval)
        subject = canonical_budget_subject_key(context)
        async with sessions() as session:
            row = (
                (
                    await session.execute(
                        sa.text("SELECT * FROM funder_authorities WHERE subject_key=:subject"), {"subject": subject}
                    )
                )
                .mappings()
                .one()
            )
            assert row["status"] == "rebuilding"
            assert not row["legacy_dirty"]
            assert row["epoch"] == 0
            fence = fence_from_row(row)
            # Do not let the unrelated fixture pool obscure this selection test.
            await session.execute(sa.text("UPDATE funder_authorities SET reconciled_at=now()"))
            await session.commit()
        try:
            assert await reconcile_due_funders(sessions, authority) == {}
            async with sessions() as session:
                await session.execute(
                    sa.text(
                        "UPDATE funder_authorities SET lease_until=now()-interval '1 second' WHERE subject_key=:subject"
                    ),
                    {"subject": subject},
                )
                await session.commit()
            result = await reconcile_due_funders(sessions, authority)
            if result == {"checkpointed": 1}:
                result = await reconcile_due_funders(sessions, authority)
            assert result == {"recovered": 1}
            current = await funder_first_use.ensure_runtime_fence(
                sessions, authority, context=context, instant=datetime.now(timezone.utc)
            )
            assert current.generation != fence.generation
            assert (await authority.read(current)).settled_usd == 0
        finally:
            keys = [key async for key in authority.redis.scan_iter(match=f"{fence.prefix}:*")]
            if keys:
                await authority.redis.delete(*keys)


async def dispatch(context):
    from dataclasses import replace

    from tests.component.llm.test_litellm_service_core import _local_charge_plan

    return await llm.arm_provider_dispatch_accounting(
        tenant_id="es268-disposable",
        model="openai/gpt-5.4-mini",
        usage_event_key=uuid.uuid4().hex,
        budget_reservations=None,
        price_snapshot=_price_snapshot(),
        charge_plan=replace(
            _local_charge_plan("openai/gpt-5.4-mini"),
            billing_scope_id="local-development",
            credential_version_id="local-development",
        ),
        request_params={"messages": [{"role": "user", "content": "hello"}], "max_tokens": 100},
        context=LLMUsageContext(budget_context=context),
    )


@pytest.mark.parametrize("enforce", [False, True])
async def test_redis_initialization_failure_blocks_unbound_chat_regardless_of_caps(monkeypatch, enforce):
    from redis.exceptions import ConnectionError

    from framework.budget import funder_first_use

    monkeypatch.setattr(config, "AGENTFLOW_CHAT_BUDGET_ENFORCEMENT_ENABLED", enforce)
    monkeypatch.setattr(config.settings, "ENVIRONMENT", "test")
    monkeypatch.setattr(llm.litellm, "token_counter", lambda **_: 1000)
    async with recovery_stack(monkeypatch) as (sessions, _, _, _, authority):
        monkeypatch.setattr(funder_runtime, "_authority", authority)
        original_eval = authority.redis.eval

        async def fail_open(script, *args):
            if script == funder_first_use._OPEN_EMPTY:
                raise ConnectionError("initialization unavailable")
            return await original_eval(script, *args)

        monkeypatch.setattr(authority.redis, "eval", fail_open)
        context = scope(uuid.uuid4().hex, independent=True)
        with pytest.raises(llm.BudgetEnforcementUnavailable, match="First-use budget initialization unavailable"):
            await dispatch(context)
        async with sessions() as session:
            assert await session.scalar(sa.text("SELECT count(*) FROM funder_attempt_bindings")) == 0
            assert await session.scalar(sa.text("SELECT count(*) FROM provider_attempt_evidence")) == 0
            assert await session.scalar(sa.text("SELECT count(*) FROM persistence_outbox")) == 0


@pytest.mark.parametrize("enforce", [False, True])
async def test_first_concurrent_chats_initialize_one_shared_pool_without_replay(monkeypatch, enforce):
    monkeypatch.setattr(config, "AGENTFLOW_CHAT_BUDGET_ENFORCEMENT_ENABLED", enforce)
    monkeypatch.setattr(config.settings, "ENVIRONMENT", "test")
    monkeypatch.setattr(llm.litellm, "token_counter", lambda **_: 1000)
    async with recovery_stack(monkeypatch) as (sessions, database, _, _, authority):
        monkeypatch.setattr(funder_runtime, "_authority", authority)
        contexts = [scope(uuid.uuid4().hex) for _ in range(4)]
        subject = canonical_budget_subject_key(contexts[0])
        statements = []

        def capture(_conn, _cursor, statement, _parameters, _context, _many):
            statements.append(statement)

        sa.event.listen(database.sync_engine, "before_cursor_execute", capture)
        fence = None
        try:
            attempts = await asyncio.gather(*(dispatch(context) for context in contexts))
            async with sessions() as session:
                row = (
                    (
                        await session.execute(
                            sa.text("SELECT * FROM funder_authorities WHERE subject_key=:subject"), {"subject": subject}
                        )
                    )
                    .mappings()
                    .one()
                )
                fence = fence_from_row(row)
                assert row["status"] == "active"
                assert fence.cap_usd == Decimal("1000")
                assert await session.scalar(sa.text("SELECT count(*) FROM funder_attempt_bindings")) == 4
            assert len({a.attempt_id for a in attempts}) == 4
            state = await authority.read(fence)
            assert state.settled_usd == 0
            assert state.active_attempts == 4
            assert state.reserved_usd > 0
            assert not any("sum(" in s.lower() and "llm_usage" in s.lower() for s in statements)
            for attempt in attempts:
                await record(attempt)
            async with sessions() as session:
                payloads = (await session.scalars(sa.text("SELECT payload FROM persistence_outbox"))).all()
                assert len(payloads) == 4
                for payload in payloads:
                    await insert_llm_usage_event_in_session(session, LlmUsageOutboxPayload.decode(payload))
                await session.commit()
                assert await session.scalar(sa.text("SELECT sum(total_cost_usd) FROM llm_usage_events")) == 1
            assert await deliver_funder_events(sessions, authority, tenant_id="es268-disposable") == 0
            state = await authority.read(fence)
            assert (state.settled_usd, state.reserved_usd, state.active_attempts) == (1, 0, 0)
            statements.clear()
            await dispatch(contexts[0])
            assert not any("llm_usage_events" in s or "LOCK TABLE" in s for s in statements)
            # Missing Redis is recovery, not a new account: never recreate zero.
            await authority.redis.delete(fence.state_key)
            if enforce:
                with pytest.raises(llm.BudgetEnforcementUnavailable):
                    await dispatch(contexts[0])
            else:
                assert await dispatch(contexts[0]) is not None
            with pytest.raises(AuthorityUnavailable):
                await authority.read(fence)
        finally:
            sa.event.remove(database.sync_engine, "before_cursor_execute", capture)
            if fence:
                keys = [key async for key in authority.redis.scan_iter(match=f"{fence.prefix}:*")]
                if keys:
                    await authority.redis.delete(*keys)


@pytest.mark.parametrize("enforce", [False, True])
async def test_existing_unbound_usage_is_not_zero_initialized(monkeypatch, enforce):
    monkeypatch.setattr(config, "AGENTFLOW_CHAT_BUDGET_ENFORCEMENT_ENABLED", enforce)
    monkeypatch.setattr(config.settings, "ENVIRONMENT", "test")
    monkeypatch.setattr(llm.litellm, "token_counter", lambda **_: 1000)
    async with recovery_stack(monkeypatch) as (sessions, _, _, _, authority):
        monkeypatch.setattr(funder_runtime, "_authority", authority)
        context = scope(uuid.uuid4().hex, independent=True)
        from datetime import datetime, timezone

        from framework.budget.funder_authority import FunderFence
        from framework.budget.identity import TenantShardIdentity

        historical = FunderFence(
            TenantShardIdentity.from_tenant_database(environment="test", tenant_database="es268-disposable"),
            canonical_budget_subject_key(context),
            datetime.now(timezone.utc).date().replace(day=1),
            uuid.uuid4(),
            "a" * 64,
            Decimal("1000"),
        )
        await historical_event(sessions, historical, Decimal("0.25"))
        with pytest.raises(llm.BudgetEnforcementUnavailable, match="Existing accounting requires recovery"):
            await dispatch(context)
        async with sessions() as session:
            assert await session.scalar(sa.text("SELECT count(*) FROM provider_attempt_evidence")) == 0
            assert await session.scalar(sa.text("SELECT count(*) FROM funder_attempt_bindings")) == 0
            assert (
                await session.scalar(
                    sa.text("SELECT count(*) FROM funder_authorities WHERE subject_key=:subject"),
                    {"subject": canonical_budget_subject_key(context)},
                )
                == 0
            )
            assert await session.scalar(sa.text("SELECT sum(total_cost_usd) FROM llm_usage_events")) == Decimal("0.25")


async def test_explicit_worker_tenant_scopes_admission_and_rejects_conflicting_context(monkeypatch):
    from framework.database import connection

    monkeypatch.setattr(config.settings, "ENVIRONMENT", "test")
    monkeypatch.setattr(config, "AGENTFLOW_CHAT_BUDGET_ENFORCEMENT_ENABLED", True)
    monkeypatch.setattr(llm.litellm, "token_counter", lambda **_: 1000)
    async with recovery_stack(monkeypatch) as (sessions, _, context, fence, authority):
        monkeypatch.setattr(funder_runtime, "_authority", authority)
        previous = connection.get_current_tenant()
        try:
            connection.set_current_tenant("another-tenant")
            with pytest.raises(llm.LLMUsageAccountingError, match="tenant differs"):
                await dispatch(context)
            async with sessions() as session:
                assert await session.scalar(sa.text("SELECT count(*) FROM provider_attempt_evidence")) == 0
            connection.set_current_tenant(None)
            attempt = await dispatch(context)
            assert attempt.tenant_id == "es268-disposable"
            assert connection.get_current_tenant() is None
            async with sessions() as session:
                assert (
                    await session.execute(sa.text("SELECT tenant_name, phase FROM provider_attempt_evidence"))
                ).all() == [("es268-disposable", "dispatchable")]
            assert (await authority.read(fence)).reserved_usd > 0
        finally:
            connection.set_current_tenant(previous)
