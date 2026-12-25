"""Bounded retry and content-free machine operations retain the original durable intent."""

from uuid import uuid4

from fastapi import FastAPI
import httpx
import pytest
import sqlalchemy as sa

from agentflow_core import outbox_service as outbox
from agentflow_core.app.api_errors import ApiError, api_error_handler
from agentflow_core.app.endpoints import outbox_operations as api
from agentflow_core.app.middleware.auth import get_current_principal
from agentflow_core.database.connection import get_async_session
from tests.fixtures.principals import authenticated_principal_fixture, set_full_context_fixture

pytestmark = [pytest.mark.integration, pytest.mark.database]


def operator(tenant, *, kind="machine", scopes=(api.OUTBOX_OPERATIONS_SCOPE,)):
    return authenticated_principal_fixture(
        user_id="outbox-operator", principal_type=kind, tenant_name=tenant, token_scopes=scopes
    )


def identity_dependency(principal):
    return lambda: principal


async def snapshot(entry_id):
    async with get_async_session() as session:
        return (
            (
                await session.execute(
                    sa.text("""SELECT payload,attempts,last_error,
            next_retry_at='infinity'::timestamptz AS parked FROM persistence_outbox WHERE id=:id"""),
                    {"id": entry_id},
                )
            )
            .mappings()
            .one_or_none()
        )


async def due(entry_id):
    async with get_async_session() as session:
        await session.execute(
            sa.text(
                "UPDATE persistence_outbox SET next_retry_at=now(), "
                "state=CASE WHEN state='claimed' THEN state ELSE 'pending' END WHERE id=:id"
            ),
            {"id": entry_id},
        )
        await session.commit()


async def test_capped_handler_parks_then_one_audited_operator_attempt_preserves_original_intent(processing_tenant):
    principal = operator(processing_tenant)
    set_full_context_fixture(None, processing_tenant, principal.user_id, auth_principal=principal)
    app = FastAPI()
    app.include_router(api.router)
    app.dependency_overrides[get_current_principal] = identity_dependency(principal)
    handler_name = "retry_safe_" + uuid4().hex
    healthy = False
    calls = 0

    async def handler(payload, *, session):
        nonlocal calls
        calls += 1
        await session.execute(
            sa.text("""INSERT INTO outbox_retry_effects(id) VALUES(:id) ON CONFLICT DO NOTHING"""),
            {"id": payload["event_id"]},
        )
        if not healthy:
            raise RuntimeError("password=disposable-test-credential")

    outbox.register_outbox_handler(handler_name, handler, retry_policy=outbox.OutboxRetryPolicy(2, True))
    payload = {"event_id": uuid4().hex, "private_value": "do-not-expose-this-payload"}
    async with get_async_session() as session:
        await session.execute(sa.text("CREATE TABLE outbox_retry_effects(id text PRIMARY KEY)"))
        await session.commit()
    entry_id = await outbox.enqueue_outbox(handler_name, payload, apply_inline=False)
    await outbox.drain_outbox(limit=1)
    first = await snapshot(entry_id)
    assert first["attempts"] == 1 and first["parked"] is False
    await due(entry_id)
    await outbox.drain_outbox(limit=1)
    parked = await snapshot(entry_id)
    assert parked["attempts"] == 2 and parked["parked"] is True and parked["payload"] == payload
    assert "disposable-test-credential" not in parked["last_error"]
    async with get_async_session() as session:
        assert (await session.execute(sa.text("SELECT count(*) FROM outbox_retry_effects"))).scalar_one() == 0
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://operator") as client:
        listing = await client.get("/internal/outbox/parked")
        assert listing.status_code == 200
        [entry] = listing.json()["entries"]
        assert entry["id"] == entry_id and entry["reason"] == "retry_exhausted" and entry["retry_allowed"] is True
        assert "payload" not in entry and "last_error" not in entry
        assert payload["private_value"] not in listing.text
        url = f"/internal/outbox/{entry_id}/retry"
        assert (await client.post(url, json={"expected_attempts": 1, "reason": "fixed"})).status_code == 409
        # A rolling deployment can change policy. An operator grant still
        # authorizes one retry, never the newly enlarged automatic budget.
        outbox._retry_policies[handler_name] = outbox.OutboxRetryPolicy(10, True)
        response = await client.post(url, json={"expected_attempts": 2, "reason": "one diagnostic retry"})
        assert response.status_code == 200 and response.json() == {"id": entry_id, "status": "queued"}
        assert (await snapshot(entry_id))["attempts"] == 2
        assert (await client.post(url, json={"expected_attempts": 2, "reason": "duplicate"})).status_code == 409
        await outbox.drain_outbox(limit=1)
        assert (await snapshot(entry_id))["attempts"] == 3 and (await snapshot(entry_id))["parked"] is True
        healthy = True
        assert (
            await client.post(url, json={"expected_attempts": 3, "reason": "dependency repaired"})
        ).status_code == 200
        await outbox.drain_outbox(limit=1)
        assert await snapshot(entry_id) is None and calls == 4
        assert (await client.post(url, json={"expected_attempts": 3, "reason": "already applied"})).status_code == 404
    async with get_async_session() as session:
        assert await session.scalar(sa.text("SELECT count(*) FROM outbox_retry_effects")) == 1
        assert (
            await session.scalar(
                sa.text("SELECT count(*) FROM admin_audit_events WHERE resource_id=:id AND action='outbox.retry'"),
                {"id": entry_id},
            )
            == 2
        )


async def test_operator_rejects_humans_missing_scope_invalid_body_and_permanent_quarantine(processing_tenant):
    machine = operator(processing_tenant)
    set_full_context_fixture(None, processing_tenant, machine.user_id, auth_principal=machine)
    app = FastAPI()
    # The retry route refuses through its machine_only_scope policy, a coded ApiError (SEC-2).
    app.add_exception_handler(ApiError, api_error_handler)
    app.include_router(api.router)
    payload = {"callback_secret": "retained-legacy-credential"}
    entry_id = await outbox.enqueue_outbox("deliver_run_callback", payload, apply_inline=False)
    await outbox.drain_outbox(limit=1)
    assert (await snapshot(entry_id))["parked"] is True
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://operator") as client:
        for principal in (operator(processing_tenant, kind="user"), operator(processing_tenant, scopes=())):
            app.dependency_overrides[get_current_principal] = identity_dependency(principal)
            assert (await client.get("/internal/outbox/parked")).status_code == 403
            assert (
                await client.post(
                    f"/internal/outbox/{entry_id}/retry", json={"expected_attempts": 1, "reason": "retry"}
                )
            ).status_code == 403
        app.dependency_overrides[get_current_principal] = lambda: machine
        assert (
            await client.post(f"/internal/outbox/{entry_id}/retry", json={"expected_attempts": True, "reason": "retry"})
        ).status_code == 422
        assert (
            await client.post(
                f"/internal/outbox/{entry_id}/retry", json={"expected_attempts": 1, "reason": "retry", "payload": {}}
            )
        ).status_code == 422
        assert (
            await client.post(f"/internal/outbox/{entry_id}/retry", json={"expected_attempts": 1, "reason": "retry"})
        ).status_code == 409
        response = await client.get("/internal/outbox/parked")
        assert response.status_code == 200 and response.json()["entries"][0]["retry_allowed"] is False
        assert payload["callback_secret"] not in response.text
        second = await outbox.enqueue_outbox(
            "deliver_run_callback", {"callback_secret": "another-private-value"}, apply_inline=False
        )
        await outbox.drain_outbox(limit=1)
        page1 = (await client.get("/internal/outbox/parked", params={"limit": 1})).json()
        page2 = (await client.get("/internal/outbox/parked", params={"limit": 1, "after": page1["next_cursor"]})).json()
        assert [page1["entries"][0]["id"], page2["entries"][0]["id"]] == sorted([entry_id, second])
        assert (await client.get("/internal/outbox/parked", params={"limit": 101})).status_code == 422
    assert (await snapshot(entry_id))["payload"] == payload


async def test_financial_receipt_exhaustion_retains_evidence_without_generic_operator_override(
    processing_tenant, monkeypatch
):
    from datetime import datetime, timezone
    import json

    from agentflow_core.workers.outbox_recovery import OutboxRecoveryConflict, retry_parked_outbox

    principal = operator(processing_tenant)
    set_full_context_fixture(None, processing_tenant, principal.user_id, auth_principal=principal)
    payload = {
        "usage_event_key": uuid4().hex,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "tenant_name": processing_tenant,
        "provider": "openrouter",
        "model_name": "openrouter/poolside/laguna-s-2.1",
        "pricing_version": "retained-receipt",
        "success": True,
    }

    # A retained financial intent is opaque to the outbox. The receipt reader
    # remains unavailable; parking cannot reclassify any authoritative payment.
    async def receipt_unavailable(_payload, *, session=None):
        assert session is None
        raise RuntimeError("Provider receipt remains unavailable")

    monkeypatch.setitem(outbox._handlers, "record_llm_usage", receipt_unavailable)
    async with get_async_session() as session:
        before = (
            await session.execute(sa.text("SELECT attempt_id,phase FROM provider_attempt_evidence ORDER BY attempt_id"))
        ).all()
        usage_before = await session.scalar(sa.text("SELECT count(*) FROM llm_usage_events"))
        entry_id = await session.scalar(
            sa.text("""INSERT INTO persistence_outbox(handler,payload,attempts)
            VALUES('record_llm_usage',CAST(:payload AS jsonb),63) RETURNING id"""),
            {"payload": json.dumps(payload)},
        )
        await session.commit()
    await outbox.drain_outbox(limit=1)
    row = await snapshot(entry_id)
    assert row["attempts"] == 64 and row["parked"] is True and row["payload"] == payload
    with pytest.raises(OutboxRecoveryConflict):
        await retry_parked_outbox(
            entry_id,
            expected_attempts=64,
            actor_id=principal.user_id,
            actor_kind="service",
            reason="inspect receipt first",
        )
    async with get_async_session() as session:
        assert (
            await session.execute(sa.text("SELECT attempt_id,phase FROM provider_attempt_evidence ORDER BY attempt_id"))
        ).all() == before
        assert await session.scalar(sa.text("SELECT count(*) FROM llm_usage_events")) == usage_before
