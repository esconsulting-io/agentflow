"""Real PostgreSQL proof for immutable policy versions and optimistic edits."""

from __future__ import annotations

import uuid

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from agentflow_core.budget.active_policy import get_active_budget_policy_in_session
from agentflow_core.budget.policy import BudgetPolicyDocument
from agentflow_core.budget.policy_store import (
    BudgetPolicyConflictError,
    append_budget_policy_version_in_session,
    ensure_budget_policy_in_session,
)
from agentflow_core.database.connection import tenant_context
from tests.fixtures.prerequisites import require_env

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


@pytest.fixture(autouse=True)
async def budget_tenant_context():
    async with tenant_context("budget-policy-test"):
        yield


async def test_policy_versions_are_immutable_and_stale_writers_are_rejected() -> None:
    database_url = require_env("BUDGET_TEST_DATABASE_URL", "the budget policy store runs against PostgreSQL")
    if database_url.startswith("postgresql://"):
        database_url = database_url.replace("postgresql://", "postgresql+asyncpg://", 1)
    engine = create_async_engine(database_url)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    policy_id = f"test-{uuid.uuid4().hex}"
    try:
        async with sessions() as session:
            initial = await ensure_budget_policy_in_session(
                session,
                policy_id=policy_id,
                default_document=BudgetPolicyDocument(monthly_cap_usd="100"),
            )
            await session.commit()
        assert initial.version == 1
        assert initial.lock_version == 1

        async with sessions() as session:
            updated = await append_budget_policy_version_in_session(
                session,
                policy_id=policy_id,
                document=BudgetPolicyDocument(monthly_cap_usd="200"),
                expected_lock_version=initial.lock_version,
                updated_by_user_id="admin-1",
            )
            await session.commit()
        assert updated.version == 2
        assert updated.lock_version == 2

        async with sessions() as session:
            with pytest.raises(BudgetPolicyConflictError):
                await append_budget_policy_version_in_session(
                    session,
                    policy_id=policy_id,
                    document=BudgetPolicyDocument(monthly_cap_usd="300"),
                    expected_lock_version=1,
                    updated_by_user_id="stale-admin",
                )
            await session.rollback()

        async with sessions() as session:
            active = await get_active_budget_policy_in_session(session, policy_id=policy_id)
            versions = await session.scalar(
                sa.text("SELECT count(*) FROM budget_policy_versions WHERE policy_id = :policy_id"),
                {"policy_id": policy_id},
            )
        assert active.document.monthly_cap_usd == 200
        assert versions == 2
    finally:
        async with sessions() as session:
            await session.execute(
                sa.text("DELETE FROM budget_policy_active WHERE policy_id = :policy_id"),
                {"policy_id": policy_id},
            )
            await session.execute(
                sa.text("DELETE FROM budget_policy_versions WHERE policy_id = :policy_id"),
                {"policy_id": policy_id},
            )
            await session.commit()
        await engine.dispose()
