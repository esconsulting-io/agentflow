"""Both sides of the partial 0231 rollout get the same lookup indexes."""

from datetime import datetime, timezone
import importlib

from alembic.migration import MigrationContext
from alembic.operations import Operations
import pytest
import sqlalchemy as sa

from tests.integration.test_durable_attempt_evidence import isolated_attempts


async def seed_settled_history(connection, count):
    """Bulk fixture with real retained terminal evidence and linked receipts."""
    await connection.execute(
        sa.text("""
        INSERT INTO provider_attempt_evidence
            (attempt_id,tenant_name,usage_event_key,created_at,phase,provider,model_name,
             budget_period_start,evidence,evidence_digest)
        SELECT md5(n::text)::uuid,'es268-disposable','scale-'||n,now(),'settled','openai','test',
            date_trunc('month',now())::date,
            '{"dispatch_evidence":{"funding":{"user_id":"qa","principal_type":"human"}}}',repeat('a',64)
        FROM generate_series(1,:count) n
    """),
        {"count": count},
    )
    await connection.execute(
        sa.text("""
        INSERT INTO provider_attempt_transitions(attempt_id,phase,payload)
        SELECT attempt_id,'settled',jsonb_build_object('usage_event_digest',repeat('b',64))
        FROM provider_attempt_evidence
    """)
    )
    await connection.execute(
        sa.text("""
        INSERT INTO llm_usage_events
            (tenant_name,user_id,principal_type,provider,model_name,pricing_version,
             usage_event_key,accounting_contract_version,usage_event_digest)
        SELECT tenant_name,'qa','human',provider,model_name,'test',usage_event_key,1,repeat('b',64)
        FROM provider_attempt_evidence
    """)
    )
    await connection.execute(sa.text("ANALYZE provider_attempt_evidence"))
    await connection.execute(sa.text("ANALYZE llm_usage_events"))


def ledger_scan_work(plan):
    node = plan[0]["Plan"]

    def visit(node):
        own = 0
        if node.get("Relation Name") == "llm_usage_events":
            own = (node["Actual Rows"] + node.get("Rows Removed by Filter", 0)) * node["Actual Loops"]
        return own + sum(visit(child) for child in node.get("Plans", []))

    return visit(node)


pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


@pytest.mark.parametrize("migration_state", ["pending", "applied", "rolled_back"])
async def test_mixed_cutoff_versions_converge_without_reopening_cohort(monkeypatch, migration_state):
    already_cut_off = migration_state != "pending"
    async with isolated_attempts(monkeypatch, legacy_cutoff=False) as fixture:
        # The fixture's engine owns a disposable schema, never a deployed DB.
        sessions, engine = fixture
        async with engine.begin() as connection:
            await connection.execute(
                sa.text("""
                INSERT INTO provider_attempt_evidence
                    (attempt_id,tenant_name,usage_event_key,created_at,phase,provider,model_name,
                     budget_period_start,evidence,evidence_digest)
                VALUES (gen_random_uuid(),'es268-disposable','unresolved',now(),'unknown','openai','test',
                        date_trunc('month',now())::date,'{}',repeat('a',64))
            """)
            )
            if already_cut_off:

                def initial_cutoff(sync):
                    with Operations.context(MigrationContext.configure(sync)):
                        importlib.import_module("migrations.versions.0231_legacy_attempt_cutoff").upgrade()

                await connection.run_sync(initial_cutoff)
                await connection.execute(
                    sa.text("""
                    INSERT INTO provider_attempt_evidence
                        (attempt_id,tenant_name,usage_event_key,created_at,phase,provider,model_name,
                         budget_period_start,evidence,evidence_digest)
                    SELECT gen_random_uuid(),tenant_name,'after-cutoff',now(),phase,provider,model_name,
                           budget_period_start,evidence,evidence_digest FROM provider_attempt_evidence
                """)
                )
            for name in ("llm_usage_events_attempt_idx", "llm_usage_events_legacy_month_idx"):
                await connection.execute(sa.text(f"DROP INDEX IF EXISTS {name}"))
            before = (
                await connection.scalar(sa.text("SELECT count(*) FROM legacy_attempt_cutoff"))
                if already_cut_off
                else None
            )
        async with engine.connect() as connection:

            def upgrade(sync):
                context = MigrationContext.configure(sync, opts={"transaction_per_migration": True})
                with Operations.context(context):
                    if migration_state != "applied":
                        with context.begin_transaction(_per_migration=True):
                            cutoff = importlib.import_module("migrations.versions.0231_legacy_attempt_cutoff")
                            if migration_state == "rolled_back":
                                cutoff.downgrade()
                            cutoff.upgrade()
                    with context.begin_transaction(_per_migration=True):
                        importlib.import_module("migrations.versions.0232_budget_lookup_indexes").upgrade()

            await connection.run_sync(upgrade)
        async with sessions() as session:
            assert await session.scalar(sa.text("SELECT count(*) FROM legacy_attempt_cutoff")) == (
                before if already_cut_off else 1
            )
            names = (
                (
                    await session.execute(
                        sa.text("""
                SELECT c.relname FROM pg_index i JOIN pg_class c ON c.oid=i.indexrelid
                WHERE i.indrelid='llm_usage_events'::regclass AND i.indisvalid
            """)
                    )
                )
                .scalars()
                .all()
            )
            assert "llm_usage_events_attempt_idx" in names
            assert "llm_usage_events_legacy_month_idx" in names


async def test_cutoff_and_runtime_avoid_repeated_full_ledger_scans(monkeypatch):
    from framework.budget.funder_cutover import legacy_snapshot_in_session

    count = 8000
    async with isolated_attempts(monkeypatch, legacy_cutoff=False) as (sessions, engine):
        async with engine.begin() as connection:
            await seed_settled_history(connection, count)
            await connection.execute(sa.text("DROP INDEX llm_usage_events_attempt_idx"))
            await connection.execute(sa.text("DROP INDEX llm_usage_events_legacy_month_idx"))
            # Model a ledger larger than the planner's hashed-subplan budget.
            # The production ledger has hundreds of thousands of receipts.
            await connection.execute(sa.text("SET LOCAL work_mem='64kB'"))
            baseline = await connection.scalar(
                sa.text("""
                EXPLAIN (ANALYZE, FORMAT JSON) SELECT p.attempt_id FROM provider_attempt_evidence p
                WHERE NOT EXISTS(SELECT 1 FROM funder_attempt_bindings b WHERE b.attempt_id=p.attempt_id)
                AND (p.phase IN ('dispatchable','unknown') OR (p.phase='settled' AND NOT EXISTS(
                    SELECT 1 FROM llm_usage_events u WHERE u.provider_attempt_id=p.attempt_id)))
            """)
            )
            assert ledger_scan_work(baseline) > count * count / 4

        statements = []

        def capture(_conn, _cursor, statement, _parameters, _context, _many):
            if "INSERT INTO legacy_attempt_cutoff" in statement:
                statements.append(statement)

        sa.event.listen(engine.sync_engine, "before_cursor_execute", capture)
        async with engine.connect() as connection:

            def upgrade(sync):
                context = MigrationContext.configure(sync)
                with context.begin_transaction(), Operations.context(context):
                    importlib.import_module("migrations.versions.0231_legacy_attempt_cutoff").upgrade()

            await connection.run_sync(upgrade)
        sa.event.remove(engine.sync_engine, "before_cursor_execute", capture)
        async with sessions() as session:
            await session.execute(sa.text("SET LOCAL work_mem='64kB'"))
            select = statements[0][statements[0].index("SELECT p.attempt_id") :]
            plan = await session.scalar(sa.text("EXPLAIN (ANALYZE, FORMAT JSON) " + select))
            assert ledger_scan_work(plan) <= count * 2
            assert await session.scalar(sa.text("SELECT count(*) FROM legacy_attempt_cutoff")) == 0

            class CheckedSession:
                async def scalar(self, statement, params):
                    plan = await session.scalar(sa.text("EXPLAIN (ANALYZE, FORMAT JSON) " + str(statement)), params)
                    assert ledger_scan_work(plan) <= count * 2
                    return await session.scalar(statement, params)

                async def execute(self, statement, params):
                    return await session.execute(statement, params)

            snapshot = await legacy_snapshot_in_session(
                CheckedSession(),
                tenant="es268-disposable",
                subject="tenant:test",
                period=datetime.now(timezone.utc).date().replace(day=1),
                include_unscoped=True,
            )
            assert snapshot["legacy_event_count"] == count
            print(f"ledger scan work: old={ledger_scan_work(baseline)}, repaired={ledger_scan_work(plan)}")


async def test_failed_concurrent_index_build_is_repaired_on_retry(monkeypatch):
    async with isolated_attempts(monkeypatch) as (_sessions, engine):
        async with engine.begin() as connection:
            await seed_settled_history(connection, 2)
            await connection.execute(sa.text("DROP INDEX llm_usage_events_attempt_idx"))
        async with engine.connect() as connection:

            def upgrade(sync):
                context = MigrationContext.configure(sync)
                with context.begin_transaction(), Operations.context(context):
                    with context.autocommit_block(), pytest.raises(sa.exc.IntegrityError):
                        # PostgreSQL retains an invalid index after this failed build.
                        sync.execute(
                            sa.text(
                                "CREATE UNIQUE INDEX CONCURRENTLY llm_usage_events_attempt_idx "
                                "ON llm_usage_events(tenant_name)"
                            )
                        )
                    # Session-level values survive the autocommit boundary.
                    sync.execute(sa.text("SET statement_timeout='17s'"))
                    sync.execute(sa.text("SET lock_timeout='3s'"))
                    importlib.import_module("migrations.versions.0232_budget_lookup_indexes").upgrade()
                    assert sync.scalar(sa.text("SHOW statement_timeout")) == "17s"
                    assert sync.scalar(sa.text("SHOW lock_timeout")) == "3s"
                    assert sync.scalar(
                        sa.text(
                            "SELECT indisvalid FROM pg_index WHERE indexrelid='llm_usage_events_attempt_idx'::regclass"
                        )
                    )

            await connection.run_sync(upgrade)


async def test_user_admission_scales_with_settled_history(monkeypatch):
    from framework.billing.attempt_funding import AttemptFundingEvidence
    from framework.budget.user_admission import require_user_admission_in_session
    from framework.database.migration_models import UserBudgetConfig
    from tests.integration.test_funder_cutover import cutover_stack

    async with cutover_stack(monkeypatch, user_cap=1) as (sessions, engine, context, fence, _authority):
        async with engine.begin() as connection:
            await seed_settled_history(connection, 8000)
            await connection.run_sync(UserBudgetConfig.__table__.create)
        async with sessions() as session:
            await session.execute(sa.text("SET LOCAL work_mem='64kB'"))
            checked = []

            class CheckedSession:
                async def scalar(self, statement, params):
                    if "SELECT CASE WHEN EXISTS" in str(statement):
                        plan = await session.scalar(sa.text("EXPLAIN (ANALYZE, FORMAT JSON) " + str(statement)), params)
                        assert ledger_scan_work(plan) <= 16000
                        checked.append(True)
                    return await session.scalar(statement, params)

                async def execute(self, statement, params):
                    return await session.execute(statement, params)

            funding = AttemptFundingEvidence(
                tenant_id="es268-disposable",
                captured_at=datetime.now(timezone.utc),
                context=context,
                user_id="qa",
                principal_type="human",
            )
            await require_user_admission_in_session(CheckedSession(), funding=funding, period_start=fence.period_start)
            assert checked == [True]


async def test_cutoff_failure_after_indexes_can_retry_without_partial_cohort(monkeypatch):
    async with isolated_attempts(monkeypatch, legacy_cutoff=False) as (sessions, engine):
        async with engine.begin() as connection:
            await connection.execute(sa.text("DROP INDEX llm_usage_events_attempt_idx"))

        def interrupt(_conn, _cursor, statement, _params, _context, _many):
            if "CREATE TABLE legacy_attempt_cutoff" in statement:
                raise RuntimeError("simulated cutoff interruption")

        def upgrade(sync):
            context = MigrationContext.configure(sync)
            with context.begin_transaction(), Operations.context(context):
                importlib.import_module("migrations.versions.0231_legacy_attempt_cutoff").upgrade()

        sa.event.listen(engine.sync_engine, "before_cursor_execute", interrupt)
        try:
            async with engine.connect() as connection:
                with pytest.raises(RuntimeError, match="simulated cutoff interruption"):
                    await connection.run_sync(upgrade)
        finally:
            sa.event.remove(engine.sync_engine, "before_cursor_execute", interrupt)
        async with sessions() as session:
            assert await session.scalar(sa.text("SELECT to_regclass('legacy_attempt_cutoff')")) is None
            assert await session.scalar(
                sa.text("SELECT indisvalid FROM pg_index WHERE indexrelid='llm_usage_events_attempt_idx'::regclass")
            )
        async with engine.connect() as connection:
            await connection.run_sync(upgrade)
        async with sessions() as session:
            assert await session.scalar(sa.text("SELECT count(*) FROM legacy_attempt_cutoff")) == 0
