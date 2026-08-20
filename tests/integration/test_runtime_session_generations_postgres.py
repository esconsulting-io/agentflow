"""Real-PostgreSQL proof for atomic opaque runtime-session rotation."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import os
import uuid

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from framework.database.base import asyncpg_pgbouncer_connect_args, with_pgbouncer_dialect_args
from framework.execution.runtime_sessions import (
    RuntimeSessionReplayError,
    issue_runtime_snapshot_in_session,
    load_runtime_snapshot_in_session,
    revoke_runtime_snapshots_for_scope_in_session,
    runtime_principal_key,
)

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


def _database_url() -> str:
    value = os.getenv("RUNTIME_SESSION_TEST_DATABASE_URL")
    if not value:
        pytest.skip("RUNTIME_SESSION_TEST_DATABASE_URL is required")
    return with_pgbouncer_dialect_args(value.replace("postgresql://", "postgresql+asyncpg://", 1))


async def test_rotation_atomically_invalidates_the_previous_snapshot() -> None:
    engine = create_async_engine(
        _database_url(),
        pool_size=2,
        max_overflow=0,
        connect_args=asyncpg_pgbouncer_connect_args(True),
    )
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    family = uuid.uuid4()
    principal_key = runtime_principal_key(
        provider="integration",
        issuer="https://issuer.integration.test",
        subject=f"subject-{uuid.uuid4().hex}",
    )
    context = {
        "runtime": {
            "provider": "integration",
            "tenant": "budget_lab",
            "scopePath": [
                {
                    "provider": "integration",
                    "scopeType": "account",
                    "scopeId": "account-1",
                    "displayName": "Account 1",
                }
            ],
            "effectiveConfig": {},
            "budgetContext": {
                "provider": "default",
                "primarySubject": {
                    "provider": "default",
                    "subjectType": "tenant",
                    "subjectId": "budget_lab",
                },
            },
        }
    }
    expires_at = datetime.now(timezone.utc) + timedelta(minutes=10)
    # A snapshot records the identity it was issued to and the policy it was
    # sealed against, so a rotation can be fenced against both.
    snapshot_identity = {
        "tenant_name": "budget_lab",
        "principal_id": f"principal-{uuid.uuid4().hex}",
        "principal_type": "user",
        "provider": "integration",
    }
    snapshot_policy = {
        "canonical_partition_key": "integration:account-1",
        "policy_revision": uuid.uuid4(),
        "policy_digest": "d" * 64,
        "scope_path": context["runtime"]["scopePath"],
        "resource_keys": ["tool:example"],
    }
    try:
        async with sessions() as session, session.begin():
            first = await issue_runtime_snapshot_in_session(
                session,
                principal_key=principal_key,
                session_family=family,
                context_document=context,
                expires_at=expires_at,
                **snapshot_identity,
                **snapshot_policy,
            )
        async with sessions() as session:
            loaded = await load_runtime_snapshot_in_session(
                session,
                snapshot_id=first.snapshot_id,
                principal_key=principal_key,
                session_family=family,
                generation=first.generation,
                context_digest=first.context_digest,
                tenant_name=snapshot_identity["tenant_name"],
                principal_id=snapshot_identity["principal_id"],
                principal_type=snapshot_identity["principal_type"],
                expected_provider=snapshot_identity["provider"],
            )
        assert loaded.context_document == context

        async with sessions() as session, session.begin():
            second = await issue_runtime_snapshot_in_session(
                session,
                principal_key=principal_key,
                session_family=family,
                context_document=context,
                expires_at=expires_at,
                **snapshot_identity,
                **snapshot_policy,
            )
        assert second.generation == first.generation + 1

        async with sessions() as session:
            with pytest.raises(RuntimeSessionReplayError, match="stale or unavailable"):
                await load_runtime_snapshot_in_session(
                    session,
                    snapshot_id=first.snapshot_id,
                    principal_key=principal_key,
                    session_family=family,
                    generation=first.generation,
                    context_digest=first.context_digest,
                    tenant_name=snapshot_identity["tenant_name"],
                    principal_id=snapshot_identity["principal_id"],
                    principal_type=snapshot_identity["principal_type"],
                    expected_provider=snapshot_identity["provider"],
                )
            current = await load_runtime_snapshot_in_session(
                session,
                snapshot_id=second.snapshot_id,
                principal_key=principal_key,
                session_family=family,
                generation=second.generation,
                context_digest=second.context_digest,
                tenant_name=snapshot_identity["tenant_name"],
                principal_id=snapshot_identity["principal_id"],
                principal_type=snapshot_identity["principal_type"],
                expected_provider=snapshot_identity["provider"],
            )
            generation = await session.scalar(
                sa.text(
                    """
                    SELECT generation FROM runtime_session_generations
                    WHERE principal_key = :principal_key AND session_family = :session_family
                    """
                ),
                {"principal_key": principal_key, "session_family": family},
            )
        assert current.generation == 2
        assert generation == 2

        async with sessions() as session, session.begin():
            await revoke_runtime_snapshots_for_scope_in_session(
                session,
                provider="integration",
                scope_type="account",
                scope_id="account-1",
            )
        async with sessions() as session:
            with pytest.raises(RuntimeSessionReplayError, match="stale or unavailable"):
                await load_runtime_snapshot_in_session(
                    session,
                    snapshot_id=second.snapshot_id,
                    principal_key=principal_key,
                    session_family=family,
                    generation=second.generation,
                    context_digest=second.context_digest,
                    tenant_name=snapshot_identity["tenant_name"],
                    principal_id=snapshot_identity["principal_id"],
                    principal_type=snapshot_identity["principal_type"],
                    expected_provider=snapshot_identity["provider"],
                )
    finally:
        async with sessions() as session, session.begin():
            await session.execute(
                sa.text(
                    """
                    DELETE FROM runtime_session_generations
                    WHERE principal_key = :principal_key AND session_family = :session_family
                    """
                ),
                {"principal_key": principal_key, "session_family": family},
            )
        await engine.dispose()
