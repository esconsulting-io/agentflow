"""Accepted callback survives Redis loss and a crash after the terminal commit."""

import hmac
import json
import ssl
import subprocess
import time
from uuid import uuid4

from aiohttp import web
import pytest
import sqlalchemy as sa

from agentflow_core.app.agent_run_callbacks import _register_completion_callback
from agentflow_core.app.endpoints.shared import BaseAgentRequest
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.database import conversation_run_store as run_rows
from agentflow_core.database.connection import get_async_session, get_database
from agentflow_core.database.job_control.root_turn_authority import RootTurnLease
from agentflow_core.execution import run_callback_delivery as delivery
from agentflow_core.execution.root_turn_authority import bind_root_turn
from agentflow_core.execution.root_turn_leases import acquire_root_turn, release_root_turn
from agentflow_core.execution.run_callback_registry import (
    read_callback_delivery,
    read_run_callback_for_testing,
    register_run_callback,
)
from agentflow_core.execution.run_writes import conversation_run_store
from agentflow_core.outbox_service import drain_outbox
from agentflow_core.utils.datetime_utils import utc_now_aware
from agentflow_core.utils.encryption import get_encryption_service
from tests.integration import (
    test_durable_approval_dispatch as approval_fixtures,
    test_root_turn_ownership as ownership_fixtures,
)

conversation = ownership_fixtures.conversation
restartable_redis = approval_fixtures.restartable_redis
_start_run = ownership_fixtures._start_run

pytestmark = [pytest.mark.integration, pytest.mark.database]
SECRET = "durable-callback-signing-secret-1234"


@pytest.fixture
async def receiver(monkeypatch, tmp_path):
    certificate, key = tmp_path / "cert.pem", tmp_path / "key.pem"
    subprocess.run(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-keyout",
            str(key),
            "-out",
            str(certificate),
            "-days",
            "1",
            "-subj",
            "/CN=127.0.0.1",
            "-addext",
            "subjectAltName=IP:127.0.0.1",
        ],
        check=True,
        capture_output=True,
    )
    server_tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_tls.load_cert_chain(certificate, key)
    received = []

    async def callback(request):
        received.append((await request.read(), dict(request.headers)))
        return web.Response(status=503 if len(received) == 1 else 204)

    application = web.Application()
    application.router.add_post("/callback", callback)
    runner = web.AppRunner(application)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0, ssl_context=server_tls)
    await site.start()
    port = runner.addresses[0][1]
    url = f"https://127.0.0.1:{port}/callback"

    # This fixture alone admits its owned loopback TLS receiver. Production's
    # public-network gate and wire status/HMAC tests retain their own coverage.
    async def allow_owned_receiver(candidate):
        assert candidate == url
        return candidate

    monkeypatch.setattr(delivery, "assert_url_fetch_allowed", allow_owned_receiver)
    connector = delivery.aiohttp.TCPConnector
    client_tls = ssl.create_default_context(cafile=str(certificate))
    monkeypatch.setattr(delivery.aiohttp, "TCPConnector", lambda **kwargs: connector(ssl=client_tls, **kwargs))
    monkeypatch.setenv("ENCRYPTION_KEY", "0" * 64)
    get_encryption_service.cache_clear()
    try:
        yield url, received
    finally:
        await runner.cleanup()
        get_encryption_service.cache_clear()


async def test_callback_survives_restart_and_postcommit_failure_then_retries_signed_delivery(
    monkeypatch, conversation, processing_tenant, restartable_redis, receiver
):
    url, received = receiver
    run_id = await _start_run(conversation, "callback-restart")
    grant = await acquire_root_turn(conversation.id, "callback-restart", run_id=run_id)
    assert grant is not None
    current = await ConversationService.get_run(run_id)
    lease = RootTurnLease(grant.authority, time.monotonic() + 60, run_id=run_id, root_call_id=current.root_call_id)
    try:
        with bind_root_turn(lease):
            request = BaseAgentRequest(
                message="hello",
                message_id="ignored-request-message",
                stream=False,
                callback_url=url,
                callback_secret=SECRET,
            )
            assert await _register_completion_callback(request, run_id)
            stored = await read_run_callback_for_testing(run_id)
            assert stored["url"] == url and SECRET not in stored["secret_enc"]
            assert await register_run_callback(run_id, url=url, secret=SECRET)
            async with get_async_session() as session:
                with pytest.raises(sa.exc.DBAPIError, match="immutable"):
                    async with session.begin_nested():
                        await session.execute(
                            sa.text("UPDATE conversation_run_callbacks SET callback_url=:url WHERE run_id=:run"),
                            {"url": url + "/wrong", "run": run_id},
                        )
            with pytest.raises(ValueError, match="immutable"):
                await register_run_callback(run_id, url=url + "/wrong", secret=SECRET)
            await restartable_redis()
            get_encryption_service.cache_clear()

            async def crash_after_commit(_conversation_id):
                raise RuntimeError("process stopped after terminal commit")

            with monkeypatch.context() as crash:
                crash.setattr(run_rows, "notify_conversation_stream_changed", crash_after_commit)
                with pytest.raises(RuntimeError, match="after terminal commit"):
                    await ConversationService.finalize_run(run_id, status="completed")
        run = await ConversationService.get_run(run_id)
        assert run.status == "completed"
        outbox_id, payload = await read_callback_delivery(run_id)
        assert payload["body"] == {
            "run_id": run.id,
            "conversation_id": conversation.id,
            "message_id": run.message_id,
            "run_status": "completed",
        }
        assert SECRET not in json.dumps(payload)
        assert payload["callback_url"] == url
        assert await read_run_callback_for_testing(run_id) is None
        # A fresh worker uses only the committed outbox, even when Redis is empty.
        await drain_outbox(limit=1)
        assert len(received) == 1
        async with get_async_session() as session:
            assert (
                await session.scalar(sa.text("SELECT attempts FROM persistence_outbox WHERE id=:id"), {"id": outbox_id})
                == 1
            )
            await session.execute(
                sa.text("UPDATE persistence_outbox SET next_retry_at=now() WHERE id=:id"), {"id": outbox_id}
            )
            await session.commit()
        get_encryption_service.cache_clear()
        await drain_outbox(limit=1)
        assert len(received) == 2 and received[0] == received[1]
        body, headers = received[0]
        assert json.loads(body) == payload["body"]
        expected_signature = delivery.sign_callback_body(SECRET, body)
        assert hmac.compare_digest(headers[delivery.CALLBACK_SIGNATURE_HEADER], expected_signature)
        async with get_async_session() as session:
            assert (
                await session.scalar(sa.text("SELECT count(*) FROM persistence_outbox WHERE id=:id"), {"id": outbox_id})
                == 0
            )
            assert (
                await session.scalar(
                    sa.text("SELECT outbox_id::text FROM conversation_run_callbacks WHERE run_id=:run"), {"run": run_id}
                )
                == outbox_id
            )
        with bind_root_turn(lease):
            assert await ConversationService.finalize_run(run_id, status="failed") is None
        assert await read_callback_delivery(run_id) == (outbox_id, None)
        assert len(received) == 2
    finally:
        await release_root_turn(grant.authority)


async def test_callback_outbox_failure_rolls_back_terminal_cas(conversation, processing_tenant, monkeypatch):
    monkeypatch.setenv("ENCRYPTION_KEY", "0" * 64)
    get_encryption_service.cache_clear()
    run_id = await _start_run(conversation, "callback-atomic")
    grant = await acquire_root_turn(conversation.id, "callback-atomic", run_id=run_id)
    assert grant is not None
    current = await ConversationService.get_run(run_id)
    lease = RootTurnLease(grant.authority, time.monotonic() + 60, run_id=run_id, root_call_id=current.root_call_id)
    try:
        with bind_root_turn(lease):
            assert await register_run_callback(run_id, url="https://callbacks.example.test/hook", secret=SECRET)
            name = "callback_fault_" + uuid4().hex
            async with get_async_session() as session:
                await session.execute(
                    sa.text(f"""CREATE FUNCTION {name}() RETURNS trigger LANGUAGE plpgsql AS $$
                    BEGIN RAISE EXCEPTION 'callback insert fault'; END $$""")
                )
                await session.execute(
                    sa.text(f"""CREATE TRIGGER {name} BEFORE INSERT ON persistence_outbox
                    FOR EACH ROW WHEN (NEW.handler='deliver_run_callback') EXECUTE FUNCTION {name}()""")
                )
                await session.commit()
            try:
                with pytest.raises(sa.exc.DBAPIError, match="callback insert fault"):
                    await ConversationService.finalize_run(run_id, status="completed")
                assert (await ConversationService.get_run(run_id)).status == "running"
                assert await read_callback_delivery(run_id) == (None, None)
            finally:
                async with get_async_session() as session:
                    await session.execute(sa.text(f"DROP TRIGGER {name} ON persistence_outbox"))
                    await session.execute(sa.text(f"DROP FUNCTION {name}()"))
                    await session.commit()
    finally:
        await release_root_turn(grant.authority)
        get_encryption_service.cache_clear()
    # The bulk sweeper never calls the post-commit notifier. Its real terminal
    # SQL still commits exactly one failed callback, including concurrent sweeps.
    async with get_async_session() as session:
        await session.execute(
            sa.text("UPDATE conversation_runs SET updated_at=now()-interval '1 hour' WHERE id=:run"), {"run": run_id}
        )
        await session.commit()
    database = await get_database()
    assert await conversation_run_store(database).fail_orphaned_conversation_runs(
        stale_before=utc_now_aware(), error_info={"error_type": "callback_sweep_proof"}, limit=1
    ) == [conversation.id]
    outbox_id, payload = await read_callback_delivery(run_id)
    assert payload["body"]["run_status"] == "failed"
    assert payload["body"]["run_id"] == run_id
    assert (
        await conversation_run_store(database).fail_orphaned_conversation_runs(
            stale_before=utc_now_aware(), error_info={"error_type": "callback_sweep_proof"}, limit=1
        )
        == []
    )
    assert (await read_callback_delivery(run_id))[0] == outbox_id
