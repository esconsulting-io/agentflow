"""Scoped override writes synchronize admission without resetting financial state."""

from decimal import Decimal
import importlib
from types import SimpleNamespace

from alembic.migration import MigrationContext
from alembic.operations import Operations
import pytest
import sqlalchemy as sa

from agentflow_core.budget import funder_runtime
from agentflow_core.budget.contributions import (
    ScopedBudgetFundingDefinition,
    register_scoped_budget_definition_validator,
    register_scoped_budget_funding_resolver,
    restore_budget_contributions,
    snapshot_budget_contributions,
)
from agentflow_core.budget.funder_delivery import fence_from_row
from agentflow_core.budget.policy import BudgetPolicyDocument
from agentflow_core.budget.policy_store import ensure_budget_policy_in_session
from agentflow_core.database.migration_models import BudgetPolicyActive, BudgetPolicyVersion, ScopedConfigOverrideModel
from agentflow_core.scoping.scoped_config_override_service import ScopedConfigOverrideService
from tests.integration.test_funder_recovery import enroll, recovery_stack

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


async def test_scoped_create_raise_and_remove_cap_preserve_an_existing_reservation(monkeypatch):
    snapshot = snapshot_budget_contributions()
    try:
        async with recovery_stack(monkeypatch) as (sessions, database, context, fence, authority):
            await enroll(sessions, authority, fence, context)
            async with database.begin() as conn:
                for table in (
                    BudgetPolicyVersion.__table__,
                    BudgetPolicyActive.__table__,
                    ScopedConfigOverrideModel.__table__,
                ):
                    await conn.run_sync(lambda sync, table=table: table.create(sync, checkfirst=True))
                migration = importlib.import_module("agentflow_core.migrations.versions.0214_budget_change_audit")

                def upgrade(sync):
                    with Operations.context(MigrationContext.configure(sync)):
                        migration.upgrade()

                await conn.run_sync(upgrade)
            async with sessions() as session:
                await ensure_budget_policy_in_session(
                    session, policy_id="default", default_document=BudgetPolicyDocument(monthly_cap_usd=Decimal("1000"))
                )
                await session.commit()

            def resolve(*, scope, document):
                assert scope.scope_id == context.funder_subject.subject_id
                return ScopedBudgetFundingDefinition(
                    (context.funder_subject,),
                    "default",
                    Decimal(document["cap"]) if "cap" in document else None,
                )

            register_scoped_budget_definition_validator("fabrikam", lambda **_kwargs: None)
            register_scoped_budget_funding_resolver("fabrikam", resolve)

            # Runtime-session revocation is tested separately; finance is real here.
            async def revoke(*args, **kwargs):
                return None

            monkeypatch.setattr(
                "agentflow_core.scoping.scoped_config_override_service.revoke_runtime_snapshots_for_scope_in_session",
                revoke,
            )
            monkeypatch.setattr(funder_runtime.funder_runtime, "authority", authority)

            async def get_database():
                return SimpleNamespace(async_session_factory=sessions)

            service = ScopedConfigOverrideService(get_database)
            target = {
                "provider": "fabrikam",
                "scope_type": "account",
                "scope_id": context.funder_subject.subject_id,
                "user_id": "qa",
            }
            update = authority.update_policy

            async def assert_no_sql_session(*args, **kwargs):
                assert database.pool.checkedout() == 0
                return await update(*args, **kwargs)

            monkeypatch.setattr(authority, "update_policy", assert_no_sql_session)
            created = await service.upsert_override(**target, override_document={"budget": {"cap": "2"}})
            await service.patch_override_section(
                **target,
                section="budget",
                fields={"cap": "3"},
                expected_lock_version=created.lock_version,
            )
            async with sessions() as session:
                row = (await session.execute(sa.text("SELECT * FROM funder_authorities"))).mappings().one()
            state = await authority.read(fence_from_row(row))
            assert (row["cap_usd"], row["has_cap_override"], state.reserved_usd, state.available_usd) == (3, True, 1, 2)
            assert await service.clear_override(**target)
            async with sessions() as session:
                row = (await session.execute(sa.text("SELECT * FROM funder_authorities"))).mappings().one()
                assert (
                    await session.scalar(
                        sa.text("SELECT count(*) FROM funder_policy_changes WHERE applied_at IS NOT NULL")
                    )
                    == 3
                )
            state = await authority.read(fence_from_row(row))
            assert (row["cap_usd"], row["has_cap_override"], state.reserved_usd, state.available_usd) == (
                1000,
                False,
                1,
                999,
            )
    finally:
        restore_budget_contributions(snapshot)
