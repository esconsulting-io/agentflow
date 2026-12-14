"""Terminal transitions and their signed notification share a transaction and claim fence."""

from uuid import uuid4

import pytest
import sqlalchemy as sa

from framework.batch import job_cancellation, job_store as store
from framework.database.connection import get_database
from framework.execution.run_callback_registry import decrypt_run_callback_secret
from framework.utils.encryption import get_encryption_service

pytestmark = [pytest.mark.integration, pytest.mark.database]


@pytest.mark.parametrize("terminal", ["completed", "failed", "cancelled"])
async def test_terminal_callback_commits_once_and_rolls_back_with_job(processing_tenant, monkeypatch, terminal):
    monkeypatch.setenv("ENCRYPTION_KEY", "0123456789abcdef" * 4)  # pragma: allowlist secret - synthetic test key
    job_id = str(uuid4())
    secret = "test-only-completion-signing-key-value"
    descriptor = {
        "url": "https://callback.example/complete",
        "request_id": str(uuid4()),
        "secret_enc": get_encryption_service().encrypt(secret, associated_data=job_id.encode()),
    }
    await store.create_job(
        job_id=job_id,
        user_id="owner",
        items=[{"id": "item"}],
        metadata=store.JobMetadata(operation="decision", config={"completion_callback": descriptor}),
    )
    ownership = await store.mark_processing(job_id)
    db = await get_database()

    async def finish(session):
        if terminal == "cancelled":
            return await job_cancellation.mark_cancelled_in_session(session, job_id, "Stopped")
        if terminal == "failed":
            return await store.mark_failed_in_session(session, ownership, "Failed")
        return await store.mark_completed_in_session(session, ownership)

    async with db.async_session_factory() as session, session.begin():
        assert await finish(session)
        await session.rollback()
    assert (await store.get_status(job_id))["status"] == "processing"
    async with db.async_session_factory() as session, session.begin():
        assert await finish(session)
        assert not await finish(session)
    async with db.async_session_factory() as session:
        payloads = (
            (
                await session.execute(
                    sa.text(
                        "SELECT payload FROM persistence_outbox WHERE handler='deliver_run_callback' "
                        "AND payload->'body'->>'run_id'=:id"
                    ),
                    {"id": job_id},
                )
            )
            .scalars()
            .all()
        )
    assert len(payloads) == 1
    payload = payloads[0]
    assert payload["body"] == {
        "operation": "decision",
        "run_id": job_id,
        "message_id": descriptor["request_id"],
        "run_status": terminal,
    }
    assert secret not in str(payload)
    assert decrypt_run_callback_secret(job_id, payload["callback_secret_enc"]) == secret
    with pytest.raises(ValueError):
        decrypt_run_callback_secret(str(uuid4()), payload["callback_secret_enc"])
