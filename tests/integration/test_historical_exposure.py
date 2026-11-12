"""Historical uncertainty consumes an audited hold, not all available capacity."""

from dataclasses import replace
from decimal import Decimal
import uuid

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker

from framework.billing.provider_dispatch_attempt import record_provider_dispatch_unknown
from framework.budget.funder_authority import AuthorityConflict, AuthorityUnavailable
from framework.budget.funder_cutover import legacy_snapshot_in_session
from framework.budget.funder_delivery import fence_from_row
from framework.budget.funder_rebuild import rebuild_funder
from framework.budget.historical_exposure import hold_historical_exposure, list_historical_blockers
from tests.integration.test_durable_attempt_evidence import arm, record
from tests.integration.test_funder_admission import prepared
from tests.integration.test_funder_cutover import cutover_stack, historical_event
from tests.integration.test_funder_recovery import expire_operator_lease

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


async def stuck_attempt(sessions, context, fence, *, human=False, unscoped=False):
    attempt = (
        await prepared(context, ceiling=Decimal(0), dispatchable=True)
        if human
        else await arm(None if unscoped else context, ceiling=Decimal(0))
    )
    await record_provider_dispatch_unknown(attempt, reason="Timeout")
    async with sessions() as session:
        await session.execute(
            sa.text("""INSERT INTO funder_authorities(subject_key,period_start,tenant_name,environment,shard_key,
                generation,policy_digest,cap_usd,status,track_legacy,legacy_dirty,include_unscoped)
                VALUES(:subject,:period,'budget-disposable',:environment,:shard,:generation,:policy,:cap,
                    'rebuilding',true,true,:unscoped)"""),
            {
                "subject": fence.subject_key,
                "period": fence.period_start,
                "environment": fence.shard.environment,
                "shard": fence.shard.tenant_shard_key,
                "generation": fence.generation,
                "policy": fence.policy_digest,
                "cap": fence.cap_usd,
                "unscoped": context.funder_subject.subject_type == "tenant",
            },
        )
        await session.commit()
    return attempt


async def apply_hold(sessions, fence, attempt, **changes):
    async with sessions() as session:
        digest = await session.scalar(
            sa.text("SELECT evidence_digest FROM provider_attempt_evidence WHERE attempt_id=:attempt"),
            {"attempt": uuid.UUID(attempt.attempt_id)},
        )
    args = {
        "attempt_id": uuid.UUID(attempt.attempt_id),
        "expected_evidence_digest": digest,
        "exposure_usd": Decimal("0.10"),
        "actor": "qa-operator",
        "reason": "Retain unresolved provider exposure",
        "approval_reference": "qa:approved-risk-treatment",
    }
    args.update(changes)
    return await hold_historical_exposure(sessions, fence, **args)


async def test_unknown_hold_preserves_history_allows_new_admission_and_late_receipt_replaces_once(monkeypatch):
    from framework.budget.funder_reconciliation import reconcile_funder

    async with cutover_stack(monkeypatch) as (sessions, _, context, fence, authority):
        await historical_event(sessions, fence, "10")
        attempt = await stuck_attempt(sessions, context, fence)
        blockers = await list_historical_blockers(sessions, fence)
        assert [(row["attempt_id"], row["phase"], row["reserved_ceiling_usd"]) for row in blockers] == [
            (attempt.attempt_id, "unknown", "0")
        ]
        with pytest.raises(AuthorityUnavailable, match="unresolved"):
            await rebuild_funder(sessions, authority, fence, actor="qa", reason="ordinary recovery")
        assert await apply_hold(sessions, fence, attempt) == "applied"
        # Application rollback must retain approval history, and re-upgrade must
        # leave the same audit row usable rather than failing on retained schema.
        import importlib

        from alembic.migration import MigrationContext
        from alembic.operations import Operations

        migration = importlib.import_module("migrations.versions.0252_historical_exposure_holds")

        def rollback_and_reapply(connection):
            with Operations.context(MigrationContext.configure(connection)):
                migration.downgrade()
                migration.upgrade()

        async with sessions() as session:
            connection = await session.connection()
            await connection.run_sync(rollback_and_reapply)
            assert await session.scalar(sa.text("SELECT count(*) FROM historical_exposure_holds")) == 1
            await session.commit()
        assert await apply_hold(sessions, fence, attempt) == "existing"
        with pytest.raises(AuthorityConflict, match="different"):
            await apply_hold(sessions, fence, attempt, exposure_usd=Decimal("1"))
        target = await rebuild_funder(sessions, authority, fence, actor="qa", reason="approved exposure held")
        state = await authority.read(target)
        assert (state.settled_usd, state.reserved_usd, state.active_attempts) == (10, Decimal("0.10"), 1)
        assert await list_historical_blockers(sessions, target) == []
        assert await reconcile_funder(sessions, authority, target) == "matched"
        # Titan and chat use this same authority: the retained uncertainty consumes
        # only its approved amount, while an ordinary subsequent reservation works.
        next_id = uuid.uuid4()
        assert await authority.reserve(target, next_id, "b" * 64, Decimal("0.01")) == "applied"
        assert await authority.release(target, next_id, "b" * 64, "c" * 64) == "applied"
        async with sessions() as session:
            assert await session.scalar(sa.text("SELECT phase FROM provider_attempt_evidence")) == "unknown"
            assert await session.scalar(sa.text("SELECT count(*) FROM funder_attempt_bindings")) == 0
            assert await session.scalar(sa.text("SELECT count(*) FROM llm_usage_events")) == 1
        # A real charge above the approved hold is never clipped to that hold.
        assert await record(attempt, context=context)
        async with sessions() as session:
            from framework.billing.llm_usage_outbox import LlmUsageOutboxPayload
            from framework.billing.llm_usage_writer import insert_llm_usage_event_in_session

            payload = await session.scalar(sa.text("SELECT payload FROM persistence_outbox"))
            assert await insert_llm_usage_event_in_session(session, LlmUsageOutboxPayload.decode(payload))
            await session.commit()
            row = (await session.execute(sa.text("SELECT * FROM funder_authorities"))).mappings().one()
            assert row["status"] == "rebuilding" and row["legacy_dirty"]
        await expire_operator_lease(sessions)
        final = await rebuild_funder(sessions, authority, fence_from_row(row), actor="qa", reason="late receipt")
        state = await authority.read(final)
        assert (state.settled_usd, state.reserved_usd, state.active_attempts) == (Decimal("10.25"), 0, 0)
        assert await reconcile_funder(sessions, authority, final) == "matched"
        assert await apply_hold(sessions, fence, attempt) == "existing"


async def test_resolution_refuses_stale_wrong_scope_and_zero_writes(monkeypatch):
    async with cutover_stack(monkeypatch) as (sessions, _, context, fence, authority):
        attempt = await stuck_attempt(sessions, context, fence)
        for wrong in (replace(fence, generation=uuid.uuid4()), replace(fence, subject_key="d" * 64)):
            with pytest.raises(AuthorityUnavailable):
                await apply_hold(sessions, wrong, attempt)
        with pytest.raises(AuthorityConflict, match="evidence"):
            await apply_hold(sessions, fence, attempt, expected_evidence_digest="e" * 64)
        for amount in (Decimal(0), Decimal("-1"), Decimal("NaN"), Decimal("0.000000001")):
            with pytest.raises(ValueError):
                await apply_hold(sessions, fence, attempt, exposure_usd=amount)
        async with sessions() as session:
            assert await session.scalar(sa.text("SELECT count(*) FROM historical_exposure_holds")) == 0
            with pytest.raises(AuthorityUnavailable, match="unresolved"):
                await legacy_snapshot_in_session(
                    session,
                    tenant=attempt.tenant_id,
                    subject=fence.subject_key,
                    period=fence.period_start,
                    include_unscoped=False,
                )


async def test_recovery_privilege_audit_immutability_and_no_enrollment(monkeypatch):
    async with cutover_stack(monkeypatch) as (sessions, database, context, fence, _):
        attempt = await stuck_attempt(sessions, context, fence)
        async with sessions() as session:
            digest = await session.scalar(sa.text("SELECT evidence_digest FROM provider_attempt_evidence"))
        async with database.connect() as conn:
            schema = await conn.scalar(sa.text("SELECT current_schema()"))
            assert schema.startswith("budget_") and schema.replace("_", "").isalnum()
            await conn.execute(sa.text(f'GRANT USAGE ON SCHEMA "{schema}" TO pg_monitor'))
            await conn.execute(sa.text("GRANT INSERT ON historical_exposure_holds TO pg_monitor"))
            await conn.commit()
            await conn.execute(sa.text("SET SESSION AUTHORIZATION pg_monitor"))
            try:
                with pytest.raises(PermissionError, match="Dedicated"):
                    await hold_historical_exposure(
                        async_sessionmaker(conn),
                        fence,
                        attempt_id=uuid.UUID(attempt.attempt_id),
                        expected_evidence_digest=digest,
                        exposure_usd=Decimal("0.1"),
                        actor="qa",
                        reason="unauthorized hold",
                        approval_reference="qa",
                    )
                # Direct SQL cannot bypass the application role check either.
                with pytest.raises(sa.exc.DBAPIError, match="Dedicated"):
                    await conn.execute(
                        sa.text(
                            "INSERT INTO historical_exposure_holds(attempt_id,tenant_name,environment,subject_key,"
                            "period_start,generation,evidence_digest,exposure_usd,actor,reason,approval_reference) "
                            "VALUES(:id,'budget-disposable','test',:subject,:period,:generation,:digest,0.1,'qa','qa','qa')"
                        ),
                        {
                            "id": uuid.UUID(attempt.attempt_id),
                            "subject": fence.subject_key,
                            "period": fence.period_start,
                            "generation": fence.generation,
                            "digest": digest,
                        },
                    )
            finally:
                await conn.rollback()
                await conn.execute(sa.text("RESET SESSION AUTHORIZATION"))
        await apply_hold(sessions, fence, attempt)
        for sql, error in (
            ("UPDATE historical_exposure_holds SET exposure_usd=1", "append-only"),
            ("DELETE FROM historical_exposure_holds", "append-only"),
            (
                "INSERT INTO funder_attempt_bindings(attempt_id,subject_key,period_start,generation,"
                "evidence_digest,ceiling_usd) SELECT attempt_id,subject_key,period_start,generation,"
                "evidence_digest,exposure_usd FROM historical_exposure_holds",
                "cannot become",
            ),
        ):
            async with sessions() as session:
                with pytest.raises(sa.exc.DBAPIError, match=error):
                    await session.execute(sa.text(sql))


async def test_lost_begin_reply_resumes_hold_once_and_refreshes_user_cap_baseline(monkeypatch):
    from framework.budget import funder_rebuild as rebuild
    from framework.budget.user_redis import UserCounter, UserRedisCounter

    async with cutover_stack(monkeypatch, user_cap=Decimal("1")) as (sessions, _, context, fence, authority):
        attempt = await stuck_attempt(sessions, context, fence, human=True)
        await apply_hold(sessions, fence, attempt)
        run_script = rebuild._run_script

        async def lost_reply(authority_arg, script, keys, args):
            await run_script(authority_arg, script, keys, args)
            if script == rebuild._BEGIN:
                raise AuthorityUnavailable("lost begin reply")

        monkeypatch.setattr(rebuild, "_run_script", lost_reply)
        with pytest.raises(AuthorityUnavailable, match="lost begin"):
            await rebuild_funder(sessions, authority, fence, actor="qa", reason="interrupted hold recovery")
        async with sessions() as session:
            run_id = await session.scalar(sa.text("SELECT run_id FROM funder_rebuild_runs"))
        monkeypatch.setattr(rebuild, "_run_script", run_script)
        target = await rebuild_funder(sessions, authority, fence, actor="qa", reason="resume", resume_run_id=run_id)
        state = await authority.read(target)
        assert (state.settled_usd, state.reserved_usd, state.active_attempts) == (0, Decimal("0.1"), 1)
        counter = UserCounter(target.shard, target.period_start, "qa")
        _, settled, reserved = await UserRedisCounter(authority.redis).read(counter)
        assert (settled, reserved) == (0, Decimal("0.1"))
        # The hold was published to the human baseline before the funder opened.
        from framework.budget.funder_authority import ReservationDenied

        with pytest.raises(ReservationDenied, match="user_capacity"):
            await UserRedisCounter(authority.redis).reserve(
                counter, uuid.uuid4(), "d" * 64, Decimal("0.91"), Decimal("1")
            )


async def test_blocker_keyset_pages_are_readonly_and_unapproved_unknown_still_blocks(monkeypatch):
    async with cutover_stack(monkeypatch) as (sessions, _, context, fence, authority):
        first = await stuck_attempt(sessions, context, fence)
        second = await arm(context, ceiling=Decimal(0))
        await record_provider_dispatch_unknown(second, reason="Timeout")
        async with sessions() as session:
            before = (await session.execute(sa.text("SELECT * FROM funder_authorities"))).mappings().one()
        page = await list_historical_blockers(sessions, fence, limit=1)
        next_page = await list_historical_blockers(sessions, fence, after=uuid.UUID(page[0]["attempt_id"]), limit=1)
        assert {page[0]["attempt_id"], next_page[0]["attempt_id"]} == {first.attempt_id, second.attempt_id}
        assert await list_historical_blockers(sessions, fence, after=uuid.UUID(next_page[0]["attempt_id"])) == []
        async with sessions() as session:
            assert (await session.execute(sa.text("SELECT * FROM funder_authorities"))).mappings().one() == before
        await apply_hold(sessions, fence, first)
        with pytest.raises(AuthorityUnavailable, match="unresolved"):
            await rebuild_funder(sessions, authority, fence, actor="qa", reason="one unapproved attempt remains")


@pytest.mark.parametrize("treatment", ["hold", "exclude"])
async def test_late_receipt_during_historical_treatment_publication_refuses_stale_open(monkeypatch, treatment):
    from framework.billing.llm_usage_outbox import LlmUsageOutboxPayload
    from framework.billing.llm_usage_writer import insert_llm_usage_event_in_session
    from framework.budget import funder_rebuild as rebuild

    async with cutover_stack(monkeypatch) as (sessions, _, context, fence, authority):
        attempt = await stuck_attempt(sessions, context, fence)
        if treatment == "hold":
            await apply_hold(sessions, fence, attempt)
        else:
            from tests.integration.test_historical_exposure_exclusion import exclude

            await exclude(sessions, fence, attempt)
        run_script = rebuild._run_script

        async def receipt_during_publish(authority_arg, script, keys, args):
            await run_script(authority_arg, script, keys, args)
            if script == rebuild._PUBLISH:
                await record(attempt, context=context)
                async with sessions() as session:
                    payload = await session.scalar(sa.text("SELECT payload FROM persistence_outbox"))
                    assert await insert_llm_usage_event_in_session(session, LlmUsageOutboxPayload.decode(payload))
                    await session.commit()

        monkeypatch.setattr(rebuild, "_run_script", receipt_during_publish)
        with pytest.raises(AuthorityUnavailable, match="certification"):
            await rebuild_funder(sessions, authority, fence, actor="qa", reason="late receipt raced publication")
        async with sessions() as session:
            row = (await session.execute(sa.text("SELECT * FROM funder_authorities"))).mappings().one()
            assert row["status"] == "rebuilding" and row["legacy_dirty"]
        with pytest.raises(AuthorityUnavailable):
            await authority.read(fence_from_row(row))
        monkeypatch.setattr(rebuild, "_run_script", run_script)
        await expire_operator_lease(sessions)
        recovered = await rebuild_funder(sessions, authority, fence_from_row(row), actor="qa", reason="new snapshot")
        state = await authority.read(recovered)
        assert (state.settled_usd, state.reserved_usd) == (Decimal("0.25"), 0)


async def test_unscoped_hold_is_released_only_after_proven_terminal_evidence(monkeypatch):
    from framework.billing.attempt_evidence import transition_attempt_in_session
    from tests.integration.test_budget_repair_cli import operator_stack

    async with operator_stack(monkeypatch) as (sessions, _, context, fence, authority, _):
        attempt = await stuck_attempt(sessions, context, fence, unscoped=True)
        await apply_hold(sessions, fence, attempt)
        target = await rebuild_funder(sessions, authority, fence, actor="qa", reason="approved unscoped history")
        assert (await authority.read(target)).reserved_usd == Decimal("0.1")
        async with sessions() as session:
            assert await transition_attempt_in_session(
                session,
                attempt_id=attempt.attempt_id,
                tenant_id=attempt.tenant_id,
                usage_event_key=attempt.usage_event_key,
                phase="rejected",
                payload={"reason": "qa:provider_attested_no_charge"},
            )
            await session.commit()
            row = (await session.execute(sa.text("SELECT * FROM funder_authorities"))).mappings().one()
            assert row["legacy_dirty"] and row["status"] == "rebuilding"
        await expire_operator_lease(sessions)
        recovered = await rebuild_funder(
            sessions, authority, fence_from_row(row), actor="qa", reason="proven no charge"
        )
        state = await authority.read(recovered)
        assert (state.settled_usd, state.reserved_usd, state.active_attempts) == (0, 0, 0)
        async with sessions() as session:
            assert await session.scalar(sa.text("SELECT count(*) FROM historical_exposure_holds")) == 1
            assert (
                await session.scalar(sa.text("SELECT count(*) FROM provider_attempt_transitions WHERE phase='unknown'"))
                == 1
            )
