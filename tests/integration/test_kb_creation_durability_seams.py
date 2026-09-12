"""Creation-durability seam tests against real Postgres.

These exercise the seams that session-mocked unit tests structurally cannot
see, each of which shipped a live bug past multiple green reviews during the
2026-08 KB integration campaign:

- SQLAlchemy unit-of-work insert ordering against real FK constraints
  (``begin_operation`` inserted ledger rows before their attempt row).
- Idempotency fingerprints computed over real staged inputs
  (random staging keys made every identical replay 409).

Requires a disposable tenant database:

    DATABASE_URL=postgresql://...  TENANT=<scratch_tenant> \
        uv run pytest tests/integration/test_kb_creation_durability_seams.py
"""

from __future__ import annotations

import os
import uuid

import pytest
import sqlalchemy as sa

from framework.database.connection import get_async_session, set_current_tenant
from framework.knowledge.creation import CreationConflictError, ManifestInput, begin_operation

pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio,
    pytest.mark.skipif(
        not (os.getenv("DATABASE_URL") and os.getenv("TENANT")),
        reason="DATABASE_URL or TENANT required",
    ),
]

TENANT = os.getenv("TENANT", "")


@pytest.fixture(autouse=True)
def _tenant_context(monkeypatch: pytest.MonkeyPatch):
    set_current_tenant(TENANT)
    # The durable-creation flag is deployment config, not a seam under test.
    monkeypatch.setattr("framework.knowledge.creation.creation_operations_enabled", lambda: True)
    yield
    set_current_tenant(None)


def _manifest(*, object_key: str, checksum: str = "a" * 64) -> ManifestInput:
    return ManifestInput(
        source_type="file",
        source_definition={"filename": "notes.txt", "storage": "s3"},
        object_key=object_key,
        checksum_sha256=checksum,
        media_type="text/plain",
        size_bytes=42,
    )


async def _delete_operation(operation_id: uuid.UUID) -> None:
    async with get_async_session() as session:
        await session.execute(
            sa.text("DELETE FROM kb_creation_operations WHERE id = :id"),
            {"id": str(operation_id)},
        )
        await session.commit()


async def test_begin_operation_persists_the_full_staging_graph() -> None:
    """One commit must land operation, attempt, manifests, and ledger intents.

    Real Postgres FK constraints are the assertion here: the unit-of-work does
    not order inserts between mappers that share only column-level FKs, so a
    regression fails this commit with a ForeignKeyViolation.
    """
    marker = uuid.uuid4().hex[:10]
    operation = await begin_operation(
        tenant_id=TENANT,
        actor_id="integration-seams",
        idempotency_key=f"seam-graph-{marker}",
        name=f"seam-graph-kb-{marker}",
        source_type="files",
        settings={"chunk_size": None},
        manifests=[_manifest(object_key=f"temp/kb_creation_operations/{marker}/sources/0000-{marker}_notes.txt")],
        runtime_context={},
    )
    operation_id = uuid.UUID(operation["id"])
    try:
        assert operation["status"] == "staging"
        async with get_async_session() as session:
            counts = {
                table: (
                    await session.execute(
                        sa.text(f"SELECT count(*) FROM {table} WHERE operation_id = :id"),  # noqa: S608
                        {"id": str(operation_id)},
                    )
                ).scalar_one()
                for table in (
                    "kb_creation_attempts",
                    "kb_creation_source_manifests",
                    "kb_creation_resource_ledger",
                )
            }
        assert counts == {
            "kb_creation_attempts": 1,
            "kb_creation_source_manifests": 1,
            "kb_creation_resource_ledger": 1,
        }
    finally:
        await _delete_operation(operation_id)


async def test_begin_operation_replay_dedupes_and_conflicts_on_real_rows() -> None:
    """Same key + same content dedupes across differing staging keys; changed
    content conflicts. Runs against the real unique constraints so fingerprint
    composition regressions surface as the wrong outcome, not a mocked pass."""
    marker = uuid.uuid4().hex[:10]
    common = {
        "tenant_id": TENANT,
        "actor_id": "integration-seams",
        "idempotency_key": f"seam-replay-{marker}",
        "name": f"seam-replay-kb-{marker}",
        "source_type": "files",
        "settings": {"chunk_size": None},
        "runtime_context": {},
    }
    first = await begin_operation(
        manifests=[_manifest(object_key=f"temp/op/{marker}/sources/0000-11111111_notes.txt")],
        **common,
    )
    operation_id = uuid.UUID(first["id"])
    try:
        replay = await begin_operation(
            manifests=[_manifest(object_key=f"temp/op/{marker}/sources/0000-22222222_notes.txt")],
            **common,
        )
        assert replay["id"] == first["id"]

        with pytest.raises(CreationConflictError):
            await begin_operation(
                manifests=[
                    _manifest(
                        object_key=f"temp/op/{marker}/sources/0000-33333333_notes.txt",
                        checksum="b" * 64,
                    )
                ],
                **common,
            )
    finally:
        await _delete_operation(operation_id)


async def test_scoped_binding_intent_survives_persistence_and_idempotent_replay() -> None:
    """A queued/replayed upload must retain the exact selected owner intent.

    This test fails when the durable operation drops, rewrites, or excludes the
    selected scope from its real PostgreSQL idempotency contract.
    """
    marker = uuid.uuid4().hex[:10]
    binding = {
        "provider": "xplor",
        "scope_type": "account",
        "scope_id": "account-downtown",
    }
    common = {
        "tenant_id": TENANT,
        "actor_id": "downtown-admin-a",
        "idempotency_key": f"scoped-seam-{marker}",
        "name": f"downtown-parking-policy-{marker}",
        "source_type": "files",
        "settings": {"chunk_size": None},
        "runtime_context": {"knowledge_base_binding": binding},
    }
    first = await begin_operation(
        manifests=[_manifest(object_key=f"temp/op/{marker}/sources/0000-first_notes.txt")],
        **common,
    )
    operation_id = uuid.UUID(first["id"])
    try:
        async with get_async_session() as session:
            persisted_context = (
                await session.execute(
                    sa.text("SELECT runtime_context FROM kb_creation_operations WHERE id = :id"),
                    {"id": str(operation_id)},
                )
            ).scalar_one()

        assert persisted_context == {"version": 1, "knowledge_base_binding": binding}

        replay = await begin_operation(
            manifests=[_manifest(object_key=f"temp/op/{marker}/sources/0000-retry_notes.txt")],
            **common,
        )
        assert replay["id"] == first["id"]
        async with get_async_session() as session:
            replayed_context = (
                await session.execute(
                    sa.text("SELECT runtime_context FROM kb_creation_operations WHERE id = :id"),
                    {"id": str(operation_id)},
                )
            ).scalar_one()
        assert replayed_context == persisted_context

        with pytest.raises(CreationConflictError):
            await begin_operation(
                manifests=[_manifest(object_key=f"temp/op/{marker}/sources/0000-foreign_notes.txt")],
                **{
                    **common,
                    "runtime_context": {
                        "knowledge_base_binding": {
                            **binding,
                            "scope_id": "account-airport",
                        }
                    },
                },
            )
    finally:
        await _delete_operation(operation_id)
