"""Terminal transitions and their signed notification share a transaction and claim fence."""

import json
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
import sqlalchemy as sa

from agentflow_core.batch import job_cancellation, job_store as store
from agentflow_core.database.connection import get_database
from agentflow_core.execution import run_callback_delivery
from agentflow_core.execution.run_callback_registry import decrypt_run_callback_secret
from agentflow_core.utils.async_tasks import drain_background_tasks
from agentflow_core.utils.encryption import get_encryption_service

pytestmark = [pytest.mark.integration, pytest.mark.database]


@pytest.mark.parametrize("terminal", ["completed", "failed", "cancelled"])
async def test_terminal_callback_commits_once_and_rolls_back_with_job(processing_tenant, monkeypatch, terminal):
    monkeypatch.setenv("ENCRYPTION_KEY", "0123456789abcdef" * 4)  # pragma: allowlist secret - synthetic test key
    # Fail the first transport attempt so the retry worker still has a durable row.
    client = MagicMock()
    post = client.return_value.__aenter__.return_value.post
    post.side_effect = TimeoutError("receiver unavailable")
    monkeypatch.setattr(
        run_callback_delivery, "assert_url_fetch_allowed", AsyncMock(return_value="https://callback.example/complete")
    )
    monkeypatch.setattr(run_callback_delivery, "create_http_session", client)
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
    await drain_background_tasks()
    post.assert_not_called()
    assert (await store.get_status(job_id))["status"] == "processing"
    async with db.async_session_factory() as session, session.begin():
        assert await finish(session)
        assert not await finish(session)
        post.assert_not_called()
    await drain_background_tasks()
    post.assert_called_once()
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
    assert json.loads(post.call_args.kwargs["data"]) == payload["body"]
    assert secret not in str(payload)
    assert decrypt_run_callback_secret(job_id, payload["callback_secret_enc"]) == secret
    with pytest.raises(ValueError):
        decrypt_run_callback_secret(str(uuid4()), payload["callback_secret_enc"])
