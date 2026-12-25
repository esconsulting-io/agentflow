"""Real PostgreSQL proofs for scoped budget optimistic concurrency."""

from __future__ import annotations

import asyncio
from decimal import Decimal
import uuid

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from agentflow_core.budget.contributions import (
    ScopedBudgetFundingDefinition,
    register_scoped_budget_definition_validator,
    register_scoped_budget_funding_resolver,
    restore_budget_contributions,
    snapshot_budget_contributions,
)
from agentflow_core.database.connection import tenant_context
from agentflow_core.plugins.budget_context import BudgetSubject
from agentflow_core.scoping.scoped_config_override_service import (
    ScopedConfigConflictError,
    ScopedConfigOverride,
    ScopedConfigOverrideService,
)
from tests.fixtures.prerequisites import require_env

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


@pytest.fixture(autouse=True)
async def budget_tenant_context():
    async with tenant_context("scoped-budget-test"):
        yield


def _database_url() -> str:
    value = require_env("BUDGET_TEST_DATABASE_URL", "budget storage runs against PostgreSQL")
    return value.replace("postgresql://", "postgresql+asyncpg://", 1)


class _Database:
    def __init__(self, sessions: async_sessionmaker) -> None:
        self.async_session_factory = sessions


async def test_budget_section_patch_is_isolated_and_compare_and_swap_safe() -> None:
    engine = create_async_engine(_database_url())
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    database = _Database(sessions)

    async def database_provider() -> _Database:
        return database

    service = ScopedConfigOverrideService(database_provider=database_provider)
    suffix = uuid.uuid4().hex
    provider = f"budget-cas-{suffix}"
    snapshot = snapshot_budget_contributions()
    register_scoped_budget_definition_validator(provider, lambda **_kwargs: None)
    register_scoped_budget_funding_resolver(
        provider,
        lambda *, scope, document: ScopedBudgetFundingDefinition(
            (BudgetSubject(provider=provider, subject_type="account", subject_id=scope.scope_id),),
            "default",
            Decimal(str(document["monthly_budget_usd"])) if "monthly_budget_usd" in document else None,
        ),
    )
    existing_scope = f"account-existing-{suffix}"
    new_scope = f"account-new-{suffix}"

    try:
        seeded = await service.upsert_override(
            provider=provider,
            scope_type="account",
            scope_id=existing_scope,
            override_document={
                "budget": {"monthly_budget_usd": 100, "pool_enabled": True},
                "tools": {"enabled": ["search"]},
            },
            user_id="seed-user",
        )
        assert seeded.lock_version == 1

        patched = await service.patch_override_section(
            provider=provider,
            scope_type="account",
            scope_id=existing_scope,
            section="budget",
            fields={"monthly_budget_usd": 250, "pool_enabled": None},
            expected_lock_version=1,
            user_id="editor-a",
        )
        assert patched.lock_version == 2
        assert patched.override_document == {
            "budget": {"monthly_budget_usd": 250},
            "tools": {"enabled": ["search"]},
        }

        with pytest.raises(ScopedConfigConflictError):
            await service.patch_override_section(
                provider=provider,
                scope_type="account",
                scope_id=existing_scope,
                section="budget",
                fields={"monthly_budget_usd": 300},
                expected_lock_version=1,
                user_id="stale-editor",
            )

        competing = await asyncio.gather(
            *(
                service.patch_override_section(
                    provider=provider,
                    scope_type="account",
                    scope_id=new_scope,
                    section="budget",
                    fields={"monthly_budget_usd": cap},
                    expected_lock_version=0,
                    user_id=f"editor-{cap}",
                )
                for cap in (400, 500)
            ),
            return_exceptions=True,
        )
        assert sum(isinstance(result, ScopedConfigOverride) for result in competing) == 1
        assert sum(isinstance(result, ScopedConfigConflictError) for result in competing) == 1
        winner = await service.get_override(
            provider=provider,
            scope_type="account",
            scope_id=new_scope,
        )
        assert winner is not None
        assert winner.lock_version == 1
        assert winner.override_document["budget"]["monthly_budget_usd"] in {400, 500}
    finally:
        restore_budget_contributions(snapshot)
        async with sessions() as session:
            await session.execute(
                sa.text("DELETE FROM scoped_config_overrides WHERE provider = :provider"),
                {"provider": provider},
            )
            await session.commit()
        await engine.dispose()
