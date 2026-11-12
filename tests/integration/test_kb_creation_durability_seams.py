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

import asyncio
import os
from types import SimpleNamespace
import uuid

import pytest
import sqlalchemy as sa

from app.endpoints.knowledge_bases.create_from_files import _upload_durable_source_manifests
from framework.database.connection import get_async_session, set_current_tenant
from framework.knowledge import creation
from framework.knowledge.creation import (
    CreationConflictError,
    ManifestInput,
    begin_operation,
    begin_operation_with_status,
)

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


async def test_cleanup_winning_during_upload_deletes_the_late_object(monkeypatch, tmp_path) -> None:
    marker = uuid.uuid4().hex[:10]
    object_key = f"temp/kb_creation_operations/{marker}/sources/0000-{marker}_notes.txt"
    operation = await begin_operation(
        tenant_id=TENANT,
        actor_id="integration-seams",
        idempotency_key=f"seam-custody-{marker}",
        name=f"seam-custody-kb-{marker}",
        source_type="files",
        settings={"chunk_size": None},
        manifests=[_manifest(object_key=object_key)],
        runtime_context={},
    )
    operation_id = uuid.UUID(operation["id"])
    upload_started = asyncio.Event()
    finish_upload = asyncio.Event()
    events: list[str] = []
    stored: set[str] = set()

    async def delete_input(_manifest, _tenant_id) -> None:
        raise AssertionError("cleanup must defer while the upload lease is live")

    monkeypatch.setattr(creation, "_delete_retained_input", delete_input)

    class _S3:
        async def upload_file(self, _path: str, *_parts: str, **_kwargs) -> str:
            upload_started.set()
            await finish_upload.wait()
            stored.add(object_key)
            events.append("upload")
            return object_key

        async def delete_file(self, key: str) -> None:
            stored.discard(key)
            events.append("delete")

    staged_path = tmp_path / "notes.txt"
    staged_path.write_text("notes")
    try:
        upload_task = asyncio.create_task(
            _upload_durable_source_manifests(
                s3_service=_S3(),
                operation_id=str(operation_id),
                tenant_id=TENANT,
                staged_paths=[staged_path],
                manifests=[_manifest(object_key=object_key)],
            )
        )
        await upload_started.wait()
        with pytest.raises(RuntimeError, match="retained inputs"):
            await creation.release_retained_inputs(str(operation_id), TENANT)
        finish_upload.set()
        assert not await upload_task
        assert events == ["upload", "delete"]
        assert stored == set()
    finally:
        await _delete_operation(operation_id)


async def test_replay_resumes_present_and_expired_uploads(tmp_path) -> None:
    marker = uuid.uuid4().hex[:10]
    operation_id = uuid.uuid4()
    first_name = f"0000-{marker}_first.txt"
    second_name = f"0001-{marker}_second.txt"
    first_key = f"temp/kb_creation_operations/{operation_id}/sources/{first_name}"
    second_key = f"temp/kb_creation_operations/{operation_id}/sources/{second_name}"
    manifests = [_manifest(object_key=first_key), _manifest(object_key=second_key)]
    await begin_operation(
        tenant_id=TENANT,
        actor_id="integration-seams",
        idempotency_key=f"seam-partial-replay-{marker}",
        name=f"seam-partial-replay-kb-{marker}",
        source_type="files",
        settings={"chunk_size": None},
        manifests=manifests,
        runtime_context={},
        operation_id=operation_id,
    )
    first_lease = await creation.claim_retained_input_upload(str(operation_id), TENANT, first_key)
    assert first_lease is not None
    assert await creation.finish_retained_input_upload(
        str(operation_id), TENANT, first_key, first_lease, succeeded=True
    )
    async with get_async_session() as session:
        await session.execute(
            sa.update(creation.KBCreationResourceLedgerModel)
            .where(
                creation.KBCreationResourceLedgerModel.operation_id == operation_id,
                creation.KBCreationResourceLedgerModel.resource_key == second_key,
            )
            .values(
                status="uploading",
                upload_lease_token="expired-writer",
                upload_lease_expires_at=sa.func.now() - sa.text("INTERVAL '1 minute'"),
            )
        )
        await session.commit()

    first_path = tmp_path / first_name
    second_path = tmp_path / second_name
    first_path.write_text("first")
    second_path.write_text("second")
    uploaded: list[str] = []

    class _S3:
        async def upload_file(self, _path: str, *parts: str, **_kwargs) -> str:
            key = "/".join(parts)
            uploaded.append(key)
            return key

        async def delete_file(self, _key: str) -> None:
            raise AssertionError("a resumed content-stable upload must not be deleted")

    try:
        assert await _upload_durable_source_manifests(
            s3_service=_S3(),
            operation_id=str(operation_id),
            tenant_id=TENANT,
            staged_paths=[first_path, second_path],
            manifests=manifests,
        )
        assert uploaded == [second_key]
        finalized = await creation.finalize_staging_operation(
            operation_id=str(operation_id),
            tenant_id=TENANT,
            actor_id="integration-seams",
            manifests=manifests,
        )
        assert finalized["status"] == "queued"
    finally:
        await _delete_operation(operation_id)


async def test_timed_out_upload_is_cleaned_after_its_late_object_appears(monkeypatch, tmp_path) -> None:
    marker = uuid.uuid4().hex[:10]
    operation_id = uuid.uuid4()
    filename = f"0000-{marker}_notes.txt"
    object_key = f"temp/kb_creation_operations/{operation_id}/sources/{filename}"
    manifest = _manifest(object_key=object_key)
    await begin_operation(
        tenant_id=TENANT,
        actor_id="integration-seams",
        idempotency_key=f"seam-late-timeout-{marker}",
        name=f"seam-late-timeout-kb-{marker}",
        source_type="files",
        settings={"chunk_size": None},
        manifests=[manifest],
        runtime_context={},
        operation_id=operation_id,
    )
    staged_path = tmp_path / filename
    staged_path.write_text("notes")
    stored: set[str] = set()
    delete_attempts = 0
    completion: asyncio.Future[None] = asyncio.get_running_loop().create_future()

    class _TimedOutS3:
        def start_file_upload(self, _path: str, *_parts: str, **_kwargs):
            return SimpleNamespace(completion=completion)

        async def await_file_upload(self, _pending) -> str:
            raise TimeoutError("executor await timed out")

        async def delete_file(self, key: str) -> None:
            nonlocal delete_attempts
            delete_attempts += 1
            if delete_attempts == 1:
                raise RuntimeError("transient S3 delete failure")
            stored.discard(key)

    async def delete_input(_manifest, _tenant_id) -> None:
        stored.discard(object_key)

    real_finish_upload = creation.finish_retained_input_upload
    settlement_attempts = 0

    async def flaky_finish_upload(*args, **kwargs):
        nonlocal settlement_attempts
        if kwargs.get("executor_settled"):
            settlement_attempts += 1
            if settlement_attempts == 1:
                raise RuntimeError("transient settlement database failure")
        return await real_finish_upload(*args, **kwargs)

    monkeypatch.setattr(creation, "_delete_retained_input", delete_input)
    monkeypatch.setattr(creation, "finish_retained_input_upload", flaky_finish_upload)
    monkeypatch.setattr(creation, "RETAINED_INPUT_UPLOAD_RENEW_SECONDS", 0.01)
    try:
        with pytest.raises(TimeoutError, match="timed out"):
            await _upload_durable_source_manifests(
                s3_service=_TimedOutS3(),
                operation_id=str(operation_id),
                tenant_id=TENANT,
                staged_paths=[staged_path],
                manifests=[manifest],
            )

        with pytest.raises(RuntimeError, match="retained inputs"):
            await creation.release_retained_inputs(str(operation_id), TENANT)

        async with get_async_session() as session:
            await session.execute(
                sa.update(creation.KBCreationResourceLedgerModel)
                .where(
                    creation.KBCreationResourceLedgerModel.operation_id == operation_id,
                    creation.KBCreationResourceLedgerModel.resource_key == object_key,
                )
                .values(status="absent", upload_lease_token=None, upload_lease_expires_at=None)
            )
            await session.commit()

        stored.add(object_key)
        completion.set_result(None)
        for _ in range(100):
            if not stored:
                break
            await asyncio.sleep(0.01)
        assert stored == set()
        assert settlement_attempts == 3
        assert delete_attempts == 2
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
    first, first_created = await begin_operation_with_status(
        manifests=[_manifest(object_key=f"temp/op/{marker}/sources/0000-11111111_notes.txt")],
        **common,
    )
    assert first_created is True
    operation_id = uuid.UUID(first["id"])
    try:
        replay, replay_created = await begin_operation_with_status(
            manifests=[_manifest(object_key=f"temp/op/{marker}/sources/0000-22222222_notes.txt")],
            **common,
        )
        assert replay["id"] == first["id"]
        assert replay_created is False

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


@pytest.mark.parametrize(
    "admitted_policy",
    [None, {"file": {"image_text": {"version": "pdf-page-v1", "model": "openai/gpt-5.4-mini", "max_pages": 64}}}],
)
async def test_upload_replay_retains_admitted_processing_policy_when_server_defaults_change(admitted_policy) -> None:
    """A delayed identical upload must reuse its receipt and original processing policy."""
    marker = uuid.uuid4().hex[:10]
    common = {
        "tenant_id": TENANT,
        "actor_id": "integration-seams",
        "idempotency_key": f"seam-processing-policy-{marker}",
        "name": f"seam-processing-policy-kb-{marker}",
        "source_type": "files",
        "settings": {"chunk_size": None},
        "runtime_context": {},
        "manifests": [_manifest(object_key=f"temp/op/{marker}/sources/notes.txt")],
    }
    first, created = await begin_operation_with_status(source_processing_config=admitted_policy, **common)
    assert created
    operation_id = uuid.UUID(first["id"])
    try:
        changed_policy = {
            "file": {"image_text": {"version": "pdf-page-v1", "model": "openai/gpt-5.4-mini", "max_pages": 32}}
        }
        replay, replay_created = await begin_operation_with_status(source_processing_config=changed_policy, **common)
        assert replay["id"] == first["id"] and not replay_created
        async with get_async_session() as session:
            stored_settings = await session.scalar(
                sa.text("SELECT settings FROM kb_creation_operations WHERE id=:id"), {"id": operation_id}
            )
            attempts = await session.scalar(
                sa.text("SELECT count(*) FROM kb_creation_attempts WHERE operation_id=:id"), {"id": operation_id}
            )
        expected = (
            common["settings"] if admitted_policy is None else {**common["settings"], "source_config": admitted_policy}
        )
        assert stored_settings == expected and attempts == 1
        with pytest.raises(CreationConflictError):
            await begin_operation_with_status(
                **{**common, "settings": {"chunk_size": 500}},
                source_processing_config=changed_policy,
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
        "provider": "fabrikam",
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

        assert persisted_context == {"version": 1, "knowledge_base_binding": binding, "runtime_scope_snapshot": None}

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


async def test_upload_custody_lease_fences_cleanup_and_late_settlement(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A live uploader owns custody until settlement releases its exact lease."""
    marker = uuid.uuid4().hex[:10]
    object_key = f"temp/kb_creation_operations/{marker}/sources/0000-{marker}_notes.txt"
    operation = await begin_operation(
        tenant_id=TENANT,
        actor_id="integration-seams",
        idempotency_key=f"seam-upload-custody-{marker}",
        name=f"seam-upload-custody-kb-{marker}",
        source_type="files",
        settings={"chunk_size": None},
        manifests=[_manifest(object_key=object_key)],
        runtime_context={},
    )
    operation_id = uuid.UUID(operation["id"])
    deleted: list[str] = []

    async def _delete(manifest, _tenant_id: str) -> None:
        deleted.append(manifest.object_key)

    monkeypatch.setattr(creation, "_delete_retained_input", _delete)
    try:
        first_lease_token = await creation.claim_retained_input_upload(str(operation_id), TENANT, object_key)
        assert first_lease_token not in {None, creation.RETAINED_INPUT_ALREADY_PRESENT}
        assert await creation.claim_retained_input_upload(str(operation_id), TENANT, object_key) is None
        assert not await creation.renew_retained_input_upload(
            str(operation_id), TENANT, object_key, "stale-lease-token"
        )

        async with get_async_session() as session:
            await session.execute(
                sa.text(
                    "UPDATE kb_creation_resource_ledger "
                    "SET upload_lease_expires_at = now() - interval '1 second' "
                    "WHERE operation_id = :id AND resource_key = :key"
                ),
                {"id": str(operation_id), "key": object_key},
            )
            await session.commit()
        assert not await creation.renew_retained_input_upload(str(operation_id), TENANT, object_key, first_lease_token)
        lease_token = await creation.claim_retained_input_upload(str(operation_id), TENANT, object_key)
        assert lease_token not in {None, creation.RETAINED_INPUT_ALREADY_PRESENT, first_lease_token}
        assert not await creation.renew_retained_input_upload(str(operation_id), TENANT, object_key, first_lease_token)
        assert await creation.renew_retained_input_upload(str(operation_id), TENANT, object_key, lease_token)

        with pytest.raises(RuntimeError, match="retained inputs"):
            await creation.release_retained_inputs(str(operation_id), TENANT)
        assert deleted == []

        async with get_async_session() as session:
            status, persisted_token = (
                await session.execute(
                    sa.text(
                        "SELECT status, upload_lease_token FROM kb_creation_resource_ledger "
                        "WHERE operation_id = :id AND resource_key = :key"
                    ),
                    {"id": str(operation_id), "key": object_key},
                )
            ).one()
        assert (status, persisted_token) == ("cleanup_pending", lease_token)

        assert not await creation.finish_retained_input_upload(
            str(operation_id),
            TENANT,
            object_key,
            lease_token,
            succeeded=True,
        )
        await creation.release_retained_inputs(str(operation_id), TENANT)
        assert deleted == [object_key]

        async with get_async_session() as session:
            status, persisted_token = (
                await session.execute(
                    sa.text(
                        "SELECT status, upload_lease_token FROM kb_creation_resource_ledger "
                        "WHERE operation_id = :id AND resource_key = :key"
                    ),
                    {"id": str(operation_id), "key": object_key},
                )
            ).one()
        assert (status, persisted_token) == ("absent", None)
    finally:
        await _delete_operation(operation_id)
