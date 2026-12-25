"""Real PostgreSQL proof that replaced root owners cannot persist or revive writes."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from functools import partial
import os
from pathlib import Path
import socket
import sys
import uuid

import asyncpg
import pytest
import sqlalchemy as sa
from sqlalchemy.engine import make_url

from agentflow_core.database.connection import _tenant_database_registry, get_async_session, tenant_context
from agentflow_core.database.job_control.conversation_root_turn_service import guard_root_turn_transaction
from agentflow_core.database.job_control.root_turn_authority import (
    RootTurnAuthorityUnavailable,
    fence_root_turn_transaction,
)
from agentflow_core.database.migration_models import ConversationRootTurnLease
from agentflow_core.execution.root_turn_leases import (
    acquire_root_turn,
    release_root_turn,
    renew_root_turn,
)
from agentflow_core.execution_contract import RootTurnAuthorityLost
from agentflow_core.tenant_discovery import build_tenant_database_url
from tests.utils.real_data_factory import RealTestDataFactory

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.usefixtures("processing_tenant")]


@pytest.fixture
async def turn():
    conversation_id = RealTestDataFactory.create_unique_id("root-lease-conversation")
    run_id = RealTestDataFactory.create_unique_id("root-lease-run")
    async with get_async_session() as session, session.begin():
        await session.execute(
            sa.text(
                "INSERT INTO conversations (id, title, created_at, updated_at, origin_type) "
                "VALUES (:id, 'original', now(), now(), 'user_chat')"
            ),
            {"id": conversation_id},
        )
        await session.execute(
            sa.text(
                "INSERT INTO conversation_runs (id, conversation_id, status, started_at, updated_at) "
                "VALUES (:run, :id, 'running', now(), now())"
            ),
            {"id": conversation_id, "run": run_id},
        )
    yield conversation_id, run_id
    async with get_async_session() as session, session.begin():
        await session.execute(sa.text("DELETE FROM conversations WHERE id=:id"), {"id": conversation_id})


async def expire(conversation_id):
    async with get_async_session() as session, session.begin():
        await session.execute(
            sa.text(
                "UPDATE conversation_root_turn_leases SET expires_at=clock_timestamp()-interval '1 second' "
                "WHERE conversation_id=:id"
            ),
            {"id": conversation_id},
        )


async def title(conversation_id):
    async with get_async_session() as session:
        return await session.scalar(sa.text("SELECT title FROM conversations WHERE id=:id"), {"id": conversation_id})


async def write_title(session, conversation_id, value):
    await session.execute(
        sa.text("UPDATE conversations SET title=:title WHERE id=:id"), {"id": conversation_id, "title": value}
    )


async def owner(conversation_id, run_id):
    grant = await acquire_root_turn(conversation_id, run_id)
    assert grant is not None
    return grant.authority


async def test_takeover_rejects_stale_write_renew_and_release(turn):
    conversation_id, run_id = turn
    a = await owner(*turn)
    async with get_async_session() as session, guard_root_turn_transaction(session, a):
        await write_title(session, conversation_id, "owned by A")
        await session.execute(
            sa.text("UPDATE conversation_runs SET root_turn_generation=:generation WHERE id=:id"),
            {"generation": a.generation, "id": run_id},
        )
    assert await title(conversation_id) == "owned by A"
    async with get_async_session() as session:
        with pytest.raises(ValueError):
            async with guard_root_turn_transaction(session, a):
                await write_title(session, conversation_id, "rolled back")
                await session.execute(
                    sa.text("UPDATE conversation_runs SET root_turn_generation=:generation WHERE id=:id"),
                    {"generation": a.generation + 1, "id": run_id},
                )
                raise ValueError("abort protected writes")
        # Reuse the caller's session after rollback and inspect both persisted writes.
        async with guard_root_turn_transaction(session, a):
            state = (
                await session.execute(
                    sa.text(
                        "SELECT c.title, r.root_turn_generation FROM conversation_runs r "
                        "JOIN conversations c ON c.id=r.conversation_id WHERE r.id=:run"
                    ),
                    {"run": run_id},
                )
            ).one()
            assert tuple(state) == ("owned by A", a.generation)
    await expire(conversation_id)
    with pytest.raises(RootTurnAuthorityLost):
        await renew_root_turn(a)
    b = await owner(conversation_id, RealTestDataFactory.create_unique_id("replacement"))
    assert b.generation == a.generation + 1 and b.owner_id != a.owner_id
    for operation in (renew_root_turn, release_root_turn):
        with pytest.raises(RootTurnAuthorityLost):
            await operation(a)
    async with get_async_session() as session:
        with pytest.raises(RootTurnAuthorityLost):
            async with guard_root_turn_transaction(session, a):
                await write_title(session, conversation_id, "stale overwrite")
    async with get_async_session() as session, guard_root_turn_transaction(session, b):
        await write_title(session, conversation_id, "owned by B")
    assert await title(conversation_id) == "owned by B"


async def test_simultaneous_lazy_acquisition_and_release_generation(turn):
    ready = asyncio.Event()

    async def acquire(attempt):
        await ready.wait()
        return await acquire_root_turn(turn[0], attempt)

    tasks = [asyncio.create_task(acquire(RealTestDataFactory.create_unique_id("attempt"))) for _ in range(2)]
    ready.set()
    results = await asyncio.gather(*tasks)
    winners = [result.authority for result in results if result is not None]
    assert len(winners) == 1 and results.count(None) == 1
    a = winners[0]
    await release_root_turn(a)
    async with get_async_session() as session:
        released = (
            await session.execute(
                sa.text(
                    "SELECT generation, owner_id, attempt_id, expires_at "
                    "FROM conversation_root_turn_leases WHERE conversation_id=:id"
                ),
                {"id": turn[0]},
            )
        ).one()
    assert tuple(released) == (a.generation, None, None, None)
    b = await owner(*turn)
    assert b.generation == a.generation + 1 and b.owner_id != a.owner_id
    with pytest.raises(RootTurnAuthorityLost):
        await release_root_turn(a)
    await renew_root_turn(b)
    assert await acquire_root_turn(*turn) is None


@pytest.mark.parametrize(
    "field,value,error",
    [
        ("owner_id", uuid.uuid4(), RootTurnAuthorityLost),
        ("generation", 42, RootTurnAuthorityLost),
        ("attempt_id", "different-attempt", RootTurnAuthorityLost),
        (None, None, TypeError),
    ],
)
async def test_invalid_authority_rejects_persisted_mutations(turn, field, value, error):
    a = await owner(*turn)
    forged = None if field is None else replace(a, **{field: value})
    for operation in (renew_root_turn, release_root_turn):
        with pytest.raises(error):
            await operation(forged)
    async with get_async_session() as session:
        with pytest.raises(error):
            async with guard_root_turn_transaction(session, forged):
                await write_title(session, turn[0], "forged")
    assert await title(turn[0]) == "original"


async def test_expiry_checked_after_lock_wait_and_busy_takeover_queues_no_lock(turn):
    a = await owner(*turn)
    waiter_pid = None
    async with get_async_session() as holder, guard_root_turn_transaction(holder, a):
        # Deterministic database fixture: expire A while its admitted write retains the lease lock.
        await holder.execute(
            sa.text(
                "UPDATE conversation_root_turn_leases SET expires_at=clock_timestamp()-interval '1 second' "
                "WHERE conversation_id=:id"
            ),
            {"id": turn[0]},
        )
        await write_title(holder, turn[0], "linearized before takeover")
        connected = asyncio.Event()

        async def stale_write():
            nonlocal waiter_pid
            async with get_async_session() as session:
                waiter_pid = await session.scalar(sa.text("SELECT pg_backend_pid()"))
                await session.rollback()
                connected.set()
                with pytest.raises(RootTurnAuthorityLost):
                    async with guard_root_turn_transaction(session, a):
                        await write_title(session, turn[0], "late write")

        waiting = asyncio.create_task(stale_write())
        await connected.wait()
        # Observe PostgreSQL's lock queue, not an assumed scheduling delay.
        async with asyncio.timeout(4), get_async_session() as observer:
            while not await observer.scalar(
                sa.text("SELECT cardinality(pg_blocking_pids(:pid)) > 0"), {"pid": waiter_pid}
            ):
                await asyncio.sleep(0)
        assert not waiting.done()
        # A busy check reads committed state and queues no row lock ahead of the owner's fenced writes.
        assert await acquire_root_turn(turn[0], RealTestDataFactory.create_unique_id("early-takeover")) is None
    await waiting
    b = await acquire_root_turn(turn[0], RealTestDataFactory.create_unique_id("takeover"))
    assert b is not None and b.authority.generation == a.generation + 1 and b.replaced_expired_owner
    assert await title(turn[0]) == "linearized before takeover"


async def test_fence_bounds_only_its_own_lock_wait_and_aborted_writes_roll_back(turn):
    a = await owner(*turn)
    async with get_async_session() as session:
        with pytest.raises(RootTurnAuthorityUnavailable):
            async with guard_root_turn_transaction(session, a):
                # The fence's 5s lock bound applies to its own statement; the caller's settings stay intact.
                bounds = (
                    await session.execute(
                        sa.text(
                            "SELECT current_setting('lock_timeout'), current_setting('statement_timeout'), "
                            "current_setting('idle_in_transaction_session_timeout')"
                        )
                    )
                ).one()
                assert tuple(bounds) == ("0", "0", "0")
                await write_title(session, turn[0], "must roll back")
                await session.execute(sa.text("SET LOCAL statement_timeout='1ms'"))
                await session.execute(sa.text("SELECT pg_sleep(10)"))
    assert await title(turn[0]) == "original"
    # An idle owner is killed by PostgreSQL; wait for the backend's actual termination.
    async with get_async_session() as session, get_async_session() as observer:
        with pytest.raises(RootTurnAuthorityUnavailable):
            async with guard_root_turn_transaction(session, a):
                await write_title(session, turn[0], "idle write")
                pid = await session.scalar(sa.text("SELECT pg_backend_pid()"))
                await session.execute(sa.text("SET LOCAL idle_in_transaction_session_timeout='1ms'"))
                async with asyncio.timeout(4):
                    while await observer.scalar(
                        sa.text("SELECT EXISTS (SELECT 1 FROM pg_stat_activity WHERE pid=:pid)"), {"pid": pid}
                    ):
                        await observer.rollback()
                        await asyncio.sleep(0)
                await write_title(session, turn[0], "resurrected")
    assert await title(turn[0]) == "original"
    await expire(turn[0])
    assert (await owner(*turn)).generation == a.generation + 1


async def test_existing_tenant_migration_and_independent_tenant_credentials(turn, processing_tenant):
    other = RealTestDataFactory.create_unique_id("independent")
    async with get_async_session() as session, session.begin():
        await session.execute(
            sa.text(
                "INSERT INTO conversations (id, created_at, updated_at, origin_type) "
                "VALUES (:id,now(),now(), 'user_chat')"
            ),
            {"id": other},
        )
    assert (await owner(other, turn[1])).conversation_id == other
    from agentflow_core.database.tenant_provisioning import TenantProvisioner

    provisioner = TenantProvisioner()
    tenant = f"root-lease-{uuid.uuid4().hex[:12]}"
    assert await provisioner.create_database(tenant)
    try:
        # Upgrade existing data from the previous head, rather than only proving empty-DB creation.
        root = Path(__file__).parents[2]
        env = {
            **os.environ,
            "DATABASE_URL": build_tenant_database_url(tenant),
            "TENANT": tenant,
            "PYTHON_DOTENV_DISABLED": "1",
        }
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            "alembic",
            "upgrade",
            "0249_canonicalize_kb_resource_bindings",
            cwd=root,
            env=env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        _, stderr = await process.communicate()
        assert process.returncode == 0, stderr.decode()
        async with tenant_context(tenant):
            async with get_async_session() as session, session.begin():
                await session.execute(
                    sa.text("INSERT INTO conversations (id, created_at, updated_at) VALUES (:id,now(),now())"),
                    {"id": turn[0]},
                )
                await session.execute(
                    sa.text(
                        "INSERT INTO conversation_runs (id, conversation_id, status, started_at, updated_at) "
                        "VALUES (:run, :id, 'running', now(), now())"
                    ),
                    {"id": turn[0], "run": turn[1]},
                )
            await provisioner.run_migrations(tenant)
            async with get_async_session() as session:
                historical = (
                    await session.execute(
                        sa.text(
                            "SELECT root_turn_generation, admission_expires_at FROM conversation_runs WHERE id=:run"
                        ),
                        {"run": turn[1]},
                    )
                ).one()
                assert tuple(historical) == (None, None)
                assert await session.scalar(sa.text("SELECT count(*) FROM conversation_root_turn_leases")) == 0
            # Provisioning and historical upgrades are not lease-held work. Acquire
            # both owners now so setup time cannot expire the first tenant's owner.
            async with tenant_context(processing_tenant):
                a = await owner(*turn)
            b = await owner(*turn)
            assert b.generation == a.generation
            # Even coincidentally identical credentials cannot cross the tenant boundary.
            copied = replace(b, tenant_name=processing_tenant)
            with pytest.raises(ValueError):
                await release_root_turn(copied)
            async with get_async_session() as session:
                with pytest.raises(ValueError):
                    async with guard_root_turn_transaction(session, a):
                        await write_title(session, turn[0], "cross tenant")
            assert await acquire_root_turn(*turn) is None
        assert await acquire_root_turn(*turn) is None
    finally:
        entry = _tenant_database_registry.detach_for_testing(tenant)
        if entry is not None:
            await entry.close()
        result = await provisioner.deprovision_tenant(tenant, force=True, deprovision_s3_bucket=False)
        assert result.database_dropped


@pytest.mark.parametrize("failure", ["unreachable", "rejected_credentials"])
async def test_database_connection_failure_is_unavailable_and_preserves_owner(
    turn, processing_tenant, monkeypatch, failure
):
    a = await owner(*turn)

    async def dispose_tenant_connection():
        entry = _tenant_database_registry.detach_for_testing(processing_tenant)
        if entry is not None:
            await entry.close()

    await dispose_tenant_connection()
    # Reserve a local port without listening so no other service can claim it.
    with socket.socket() as unavailable:
        unavailable.bind(("127.0.0.1", 0))
        canonical_url = make_url(build_tenant_database_url(processing_tenant))
        failed_url = (
            canonical_url.set(host="127.0.0.1", port=unavailable.getsockname()[1])
            if failure == "unreachable"
            else canonical_url.set(password="rejected-test-credentials")
        )
        try:
            with monkeypatch.context() as patch:
                patch.setenv("DATABASE_URL", failed_url.render_as_string(hide_password=False))
                # CI may also export legacy endpoint aliases; keep the intentional
                # connection failure coherent so configuration validation still runs.
                for key, value in (
                    ("POSTGRES_HOST", failed_url.host),
                    ("POSTGRES_USER", failed_url.username),
                    ("POSTGRES_PASSWORD", failed_url.password),
                    ("POSTGRES_PORT", str(failed_url.port or 5432)),
                ):
                    if key in os.environ:
                        assert value is not None
                        patch.setenv(key, value)
                patch.setenv("TENANT", processing_tenant)
                # Keep the real driver and transport; bound its connection timeout for the fault injection.
                patch.setattr(
                    asyncpg, "connect", partial(asyncpg.connect, timeout=0.05 if failure == "unreachable" else 1)
                )
                for operation in (
                    lambda: acquire_root_turn(*turn),
                    lambda: renew_root_turn(a),
                    lambda: release_root_turn(a),
                ):
                    with pytest.raises(RootTurnAuthorityUnavailable) as error:
                        await operation()
                    if failure == "rejected_credentials":
                        assert isinstance(error.value.__cause__, asyncpg.InvalidPasswordError)
                async with get_async_session() as session:
                    with pytest.raises(RootTurnAuthorityUnavailable):
                        async with guard_root_turn_transaction(session, a):
                            await write_title(session, turn[0], "unavailable write")
        finally:
            await dispose_tenant_connection()
    assert await title(turn[0]) == "original"
    await renew_root_turn(a)
    async with get_async_session() as session, guard_root_turn_transaction(session, a):
        await write_title(session, turn[0], "recovered owner")
    assert await title(turn[0]) == "recovered owner"


async def test_uncommitted_expiry_cannot_be_taken_over(turn):
    a = await owner(*turn)
    async with get_async_session() as session, guard_root_turn_transaction(session, a):
        await session.execute(
            sa.text(
                "UPDATE conversation_root_turn_leases SET expires_at=clock_timestamp()-interval '1 second' "
                "WHERE conversation_id=:id"
            ),
            {"id": turn[0]},
        )
        # The expiry is not committed: the owner is still live to every other session.
        assert await acquire_root_turn(turn[0], RealTestDataFactory.create_unique_id("early")) is None
        await write_title(session, turn[0], "retained until commit")
    assert await title(turn[0]) == "retained until commit"
    assert (await owner(*turn)).generation == a.generation + 1


async def test_guard_retains_lease_lock_until_protected_commit(turn):
    a = await owner(*turn)
    async with get_async_session() as holder, guard_root_turn_transaction(holder, a):
        await write_title(holder, turn[0], "protected commit")
        # Do not update the lease in this fixture: only the production guard may lock it.
        release = asyncio.create_task(release_root_turn(a))
        try:
            async with asyncio.timeout(4), get_async_session() as observer:
                while not await observer.scalar(
                    sa.text(
                        "SELECT EXISTS (SELECT 1 FROM pg_stat_activity "
                        "WHERE query LIKE 'UPDATE conversation_root_turn_leases%' "
                        "AND cardinality(pg_blocking_pids(pid)) > 0)"
                    )
                ):
                    await observer.rollback()
                    await asyncio.sleep(0)
            assert not release.done()
        except BaseException:
            release.cancel()
            await asyncio.gather(release, return_exceptions=True)
            raise
    await release
    assert await title(turn[0]) == "protected commit"


async def test_concurrent_fences_of_one_owner_do_not_serialize(turn):
    a = await owner(*turn)
    async with (
        get_async_session() as first,
        guard_root_turn_transaction(first, a),
        get_async_session() as second,
        asyncio.timeout(2),
        guard_root_turn_transaction(second, a),
    ):
        await write_title(second, turn[0], "second writer")


async def test_fence_restores_the_callers_lock_timeout(turn):
    a = await owner(*turn)
    async with get_async_session() as session, session.begin():
        await session.execute(sa.text("SET LOCAL lock_timeout='7s'"))
        await fence_root_turn_transaction(session, a)
        assert await session.scalar(sa.text("SELECT current_setting('lock_timeout')")) == "7s"


async def test_renewal_rechecks_expiry_after_unchanged_row_lock_wait(turn):
    a = await owner(*turn)
    async with get_async_session() as session, session.begin():
        await session.execute(
            sa.text(
                "UPDATE conversation_root_turn_leases SET expires_at=clock_timestamp()+interval '2 seconds' "
                "WHERE conversation_id=:id"
            ),
            {"id": turn[0]},
        )
    async with get_async_session() as holder, guard_root_turn_transaction(holder, a):
        renewal = asyncio.create_task(renew_root_turn(a))
        async with asyncio.timeout(4), get_async_session() as observer:
            while not await observer.scalar(
                sa.text(
                    "SELECT EXISTS (SELECT 1 FROM pg_stat_activity "
                    "WHERE query LIKE '%conversation_root_turn_leases%' "
                    "AND cardinality(pg_blocking_pids(pid)) > 0)"
                )
            ):
                await observer.rollback()
                await asyncio.sleep(0)
            # Observe the committed lease becoming expired without updating the locked row.
            while not await observer.scalar(
                sa.text(
                    "SELECT expires_at <= clock_timestamp() FROM conversation_root_turn_leases "
                    "WHERE conversation_id=:id"
                ),
                {"id": turn[0]},
            ):
                await observer.rollback()
                await asyncio.sleep(0)
    with pytest.raises(RootTurnAuthorityLost):
        await renewal
    assert (await owner(*turn)).generation == a.generation + 1


@pytest.mark.parametrize("invalid", [{"generation": -1}, {"generation": 0}, {"owner_id": None}, {"attempt_id": ""}])
async def test_schema_rejects_invalid_lease_without_changing_authority(turn, invalid):
    from sqlalchemy.exc import IntegrityError

    a = await owner(*turn)
    async with get_async_session() as session:
        with pytest.raises(IntegrityError):
            async with session.begin():
                await session.execute(
                    sa.update(ConversationRootTurnLease)
                    .where(ConversationRootTurnLease.conversation_id == turn[0])
                    .values(**invalid)
                )
    async with get_async_session() as session, guard_root_turn_transaction(session, a):
        await write_title(session, turn[0], "constraint rollback kept authority")
    assert await title(turn[0]) == "constraint rollback kept authority"
