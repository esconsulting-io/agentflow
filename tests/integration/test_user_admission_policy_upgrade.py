"""An untouched policy seed must not replace the administrator's saved cap."""

from decimal import Decimal
import importlib

from alembic.migration import MigrationContext
from alembic.operations import Operations
import pytest
import sqlalchemy as sa

from framework.budget.policy_store import (
    budget_policy_digest,
    ensure_budget_policy_in_session,
    get_active_budget_policy_in_session,
)
from framework.services.tenant_config_service import get_tenant_monthly_cap
from tests.integration.test_funder_cutover import cutover_stack

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


async def test_first_provisioning_copies_the_saved_cap_and_keeps_user_policy(monkeypatch):
    from framework.budget.policy import BudgetPolicyDocument

    async with cutover_stack(monkeypatch) as (sessions, _, _, _, _), sessions() as session:
        await session.execute(sa.text("DELETE FROM budget_policy_active"))
        await session.execute(sa.text("DELETE FROM budget_policy_versions"))
        await session.execute(
            sa.text("""
                INSERT INTO tenant_config(id,monthly_budget_usd)
                VALUES ('00000000-0000-0000-0000-000000000001',2000)
            """)
        )
        policy = await ensure_budget_policy_in_session(
            session,
            policy_id="default",
            default_document=BudgetPolicyDocument(
                monthly_cap_usd=Decimal("300"), user_budget_enabled=True, user_monthly_cap_usd=Decimal("100")
            ),
        )
        assert policy.document.monthly_cap_usd == Decimal("2000")
        assert policy.document.user_budget_enabled
        assert policy.document.user_monthly_cap_usd == Decimal("100")


async def run_upgrade(database):
    migration = importlib.import_module("migrations.versions.0229_user_admission_policy")
    async with database.connect() as connection:

        def upgrade(sync):
            context = MigrationContext.configure(sync)
            with context.begin_transaction(), Operations.context(context):
                migration.upgrade()

        await connection.run_sync(upgrade)


@pytest.mark.parametrize("human_edit", [False, True])
async def test_upgrade_preserves_saved_cap_without_overwriting_a_human_policy_edit(monkeypatch, human_edit):
    async with cutover_stack(monkeypatch, user_cap=Decimal("10")) as (sessions, database, _, _, _):
        async with sessions() as session:
            await session.execute(
                sa.text("""
                INSERT INTO tenant_config(id,monthly_budget_usd)
                VALUES ('00000000-0000-0000-0000-000000000001',2000)
            """)
            )
            if human_edit:
                await session.execute(sa.text("UPDATE budget_policy_active SET updated_by_user_id='administrator'"))
            original = await session.scalar(
                sa.text("SELECT policy_document FROM budget_policy_versions WHERE version=1")
            )
            await session.commit()
        await run_upgrade(database)
        await run_upgrade(database)
        expected = Decimal("100") if human_edit else Decimal("2000")
        async with sessions() as session:
            policy = await get_active_budget_policy_in_session(session, policy_id="default")
            assert policy.document.monthly_cap_usd == expected
            assert policy.document.user_budget_enabled
            assert policy.document.user_monthly_cap_usd == Decimal("10")
            assert policy.digest == budget_policy_digest(policy.document)
            assert (
                await session.scalar(sa.text("SELECT policy_document FROM budget_policy_versions WHERE version=1"))
                == original
            )
            assert await session.scalar(sa.text("SELECT count(*) FROM funder_authorities")) == 0
            assert await session.scalar(sa.text("SELECT count(*) FROM budget_policy_versions")) == (
                1 if human_edit else 2
            )
        assert await get_tenant_monthly_cap() == float(expected)
