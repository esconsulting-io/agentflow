"""Exact xAI chat receipts survive HTTP streaming and interruption under real funding."""

import asyncio
from decimal import Decimal
import json
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
import sqlalchemy as sa

from agentflow_core.budget.funder_delivery import deliver_funder_events
from agentflow_core.context.tool_context import current_auth_principal
from agentflow_core.database.connection import get_database
from agentflow_core.llm.providers.errors import ProviderAcceptedStreamError
from agentflow_core.outbox_service import drain_outbox
from agentflow_core.utils.async_tasks import drain_background_tasks
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id
from tests.integration.test_provider_cost_persistence import (
    _create_conversation,
    _prepare_real_runtime_governance,
    _runtime_service,
)

pytestmark = [pytest.mark.integration, pytest.mark.database]


@pytest.mark.parametrize("mode", ["complete", "stream", "first-error", "after-error", "cancel"])
async def test_native_xai_exact_receipt_or_unknown_hold(processing_tenant, funded_processing_tenant, monkeypatch, mode):
    # A cancelled stream that never ends is given up after this wait for its receipt.
    monkeypatch.setattr("agentflow_core.config.settings.LLM_STREAM_TERMINAL_RECEIPT_TIMEOUT", 0.2)
    model, suffix = "xai/grok-4", uuid4().hex
    conversation_id, key = f"conv_xai_{suffix}", f"usage_xai_{suffix}"
    user = "auth0|native-xai-test"
    await _create_conversation(conversation_id=conversation_id, owner_user_id=canonical_test_user_id(user), title="xAI")
    await _prepare_real_runtime_governance(
        tenant_id=processing_tenant, updated_by=user, monkeypatch=monkeypatch, model=model
    )
    monkeypatch.setenv("XAI_API_KEY", "local-xai-only")
    sent, bodies = [], []
    usage = {"prompt_tokens": 11, "completion_tokens": 2, "total_tokens": 13, "cost_in_usd_ticks": 123456}

    class Body(httpx.AsyncByteStream):
        closed = False

        async def __aiter__(self):
            if mode != "first-error":
                yield b'data: {"choices":[{"index":0,"delta":{"content":"answer"},"finish_reason":null}]}\n\n'
            if mode in {"first-error", "after-error"}:
                yield b'data: {"error":{"message":"scripted accepted error"}}\n\n'
            elif mode == "cancel":
                await asyncio.Event().wait()
            else:
                terminal = {"id": "xai-receipt", "model": "grok-4", "choices": [], "usage": usage}
                yield f"data: {json.dumps(terminal)}\n\ndata: [DONE]\n\n".encode()

        async def aclose(self):
            self.closed = True

    def respond(request):
        sent.append(request)
        if mode == "complete":
            return httpx.Response(
                200,
                json={
                    "id": "xai-receipt",
                    "model": "grok-4",
                    "usage": usage,
                    "choices": [
                        {"index": 0, "message": {"role": "assistant", "content": "answer"}, "finish_reason": "stop"}
                    ],
                },
            )
        body = Body()
        bodies.append(body)
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=body)

    principal = authenticated_principal_fixture(
        user_id=user, tenant_name=processing_tenant, runtime_budget_context=funded_processing_tenant[0]
    )
    token = current_auth_principal.set(principal)
    try:
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            monkeypatch.setattr("agentflow_core.llm.providers.chat.get_shared_http_client", lambda: client)

            async def generate():
                result = await _runtime_service().create_chat_completion(
                    messages=[{"role": "user", "content": "Answer once"}],
                    model=model,
                    max_tokens=300,
                    temperature=0.0,
                    stream=mode != "complete",
                    tenant_id=processing_tenant,
                    context=SimpleNamespace(
                        conversation_id=conversation_id,
                        call_id=f"call_{suffix}",
                        agent_id="xai-test",
                        agent_name="MainAgent",
                    ),
                    usage_event_key=key,
                )
                if mode == "cancel":
                    await anext(result)
                    await result.aclose()
                elif mode != "complete":
                    _ = [chunk async for chunk in result]

            if mode in {"first-error", "after-error"}:
                with pytest.raises(ProviderAcceptedStreamError):
                    await generate()
            else:
                await generate()
            assert not client.is_closed
    finally:
        current_auth_principal.reset(token)
    assert len(sent) == 1
    assert all(body.closed for body in bodies)
    await drain_background_tasks(timeout=5.0)
    await drain_outbox(limit=20)
    db = await get_database()
    _, fence, authority = funded_processing_tenant
    await deliver_funder_events(db.async_session_factory, authority, tenant_id=processing_tenant)
    async with db.async_session_factory() as session:
        amounts = (
            (
                await session.execute(
                    sa.text("SELECT total_cost_usd FROM llm_usage_events WHERE usage_event_key=:key"), {"key": key}
                )
            )
            .scalars()
            .all()
        )
        phase = await session.scalar(
            sa.text("SELECT phase FROM provider_attempt_evidence WHERE usage_event_key=:key"), {"key": key}
        )
    if mode in {"complete", "stream"}:
        assert amounts == [Decimal("0.0000123456")]
        assert phase == "settled"
        assert (await authority.read(fence)).reserved_usd == 0
    else:
        assert amounts == []
        assert phase == "unknown"
        assert (await authority.read(fence)).reserved_usd > 0
