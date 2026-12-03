"""Completed provider executions retain spend even when public post-processing fails."""

from contextlib import AsyncExitStack, nullcontext
from datetime import datetime
import json
from types import SimpleNamespace
from uuid import uuid4

from aiohttp import web
import pytest
import sqlalchemy as sa

from framework.billing import dispatch_admission, usage_recording
from framework.budget.policy import exact_usd
from framework.context.tool_context import current_auth_principal
from framework.database.connection import get_database
from framework.llm import litellm_service as llm
from framework.services.outbox_service import drain_outbox
from framework.utils.async_tasks import drain_background_tasks
from tests.fixtures.principals import authenticated_principal_fixture
from tests.fixtures.provider_http import block_external_provider_http  # noqa: F401
from tests.integration.test_provider_cost_persistence import (
    OPENROUTER_MODEL,
    _create_conversation,
    _prepare_real_runtime_governance,
    _recorded_response,
    _replay_provider_http,
)
from tests.integration.test_responses_stream_failures import _fake_responses_provider

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.usefixtures("block_external_provider_http")]


@pytest.mark.parametrize("api", ["chat", "responses"])
@pytest.mark.parametrize("failure_mode", ["none", "protocol", "outbox"])
async def test_paid_postprocessing_failure_keeps_its_original_error_and_charge(
    processing_tenant, funded_processing_tenant, monkeypatch, api, failure_mode
):
    _, fence, authority = funded_processing_tenant

    class BudgetClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(fence.period_start.year, fence.period_start.month, 15, tzinfo=tz)

    # Test settlement in its enrolled pool even when wall time crosses UTC month-end.
    monkeypatch.setattr(dispatch_admission, "datetime", BudgetClock)
    outbox_unavailable = failure_mode == "outbox"
    model = OPENROUTER_MODEL if api == "chat" else "openai/gpt-5.4-mini"
    principal = authenticated_principal_fixture(user_id="settlement-parity", tenant_name=processing_tenant)
    key, conversation_id = f"settlement_{uuid4().hex}", f"conv_{uuid4().hex}"
    await _create_conversation(
        conversation_id=conversation_id, owner_user_id=principal.user_id, title="Settlement parity"
    )
    await _prepare_real_runtime_governance(
        tenant_id=processing_tenant, updated_by=principal.user_id, monkeypatch=monkeypatch, model=model
    )
    body = (
        _recorded_response("openrouter_deepseek_v4_flash_nonstream_tool_call.json")
        if api == "chat"
        else json.dumps(
            {
                "id": "resp_postprocessing",
                "object": "response",
                "created_at": 1790000000,
                "model": "gpt-5.4-mini",
                "status": "completed",
                "service_tier": "default",
                "output": [
                    {
                        "id": "msg_settlement",
                        "type": "message",
                        "role": "assistant",
                        "status": "completed",
                        "content": [{"type": "output_text", "text": "accepted", "annotations": []}],
                    }
                ],
                "usage": {
                    "input_tokens": 12,
                    "output_tokens": 3,
                    "total_tokens": 15,
                    "input_tokens_details": {"cached_tokens": 0},
                    "output_tokens_details": {"reasoning_tokens": 0},
                },
            }
        )
    )
    stack = AsyncExitStack()
    if api == "responses":

        async def accepted(request):
            return web.json_response(json.loads(body))

        sent = await stack.enter_async_context(_fake_responses_provider([accepted], monkeypatch))
    else:
        sent = []

    # Fault exactly after actual provider acceptance, at the public-output validation boundary.
    def reject_public_output(*args, **kwargs):
        raise llm.LLMProtocolError("The completed provider output violated the public contract")

    if failure_mode != "none":
        monkeypatch.setattr(
            llm,
            "_assert_public_text_delta" if api == "chat" else "_assert_responses_nonstream_output_contract",
            reject_public_output,
        )
    if api == "chat":
        # The recorded response is a tool call; ensure the text gate is reached without altering its receipt.
        payload = json.loads(body)
        payload["choices"][0]["message"]["content"] = "accepted"
        sent = await _replay_provider_http(monkeypatch, json.dumps(payload), stream=False)
    if outbox_unavailable:

        async def refuse_receipt(*args, **kwargs):
            raise ConnectionError("Receipt outbox is unavailable")

        monkeypatch.setattr(usage_recording, "enqueue_outbox_in_session", refuse_receipt)
        monkeypatch.setattr(usage_recording, "insert_llm_usage_event_in_session", refuse_receipt)
    context = SimpleNamespace(conversation_id=conversation_id, call_id=key, agent_name="MainAgent")
    token = current_auth_principal.set(principal)
    try:
        call = llm.LiteLLMService().create_chat_completion if api == "chat" else llm.LiteLLMService().create_response
        with (
            pytest.raises(llm.LLMProtocolError, match="violated the public contract")
            if failure_mode != "none"
            else nullcontext()
        ):
            await call(
                messages=[{"role": "user", "content": "Answer once"}],
                model=model,
                stream=False,
                tenant_id=processing_tenant,
                context=context,
                usage_event_key=key,
                max_tokens=100,
            )
    finally:
        current_auth_principal.reset(token)
        await stack.aclose()
    assert len(sent) == 1
    await drain_background_tasks(timeout=5)
    await drain_outbox(limit=100)
    database = await get_database()
    async with database.async_session_factory() as session:
        attempt = (
            await session.execute(
                sa.text("SELECT phase,reserved_ceiling_usd FROM provider_attempt_evidence WHERE usage_event_key=:key"),
                {"key": key},
            )
        ).one()
        usages = (
            await session.execute(
                sa.text(
                    "SELECT success,error_type,total_cost_usd,input_tokens,output_tokens FROM llm_usage_events "
                    "WHERE usage_event_key=:key"
                ),
                {"key": key},
            )
        ).all()
    state = await authority.read(fence)
    if outbox_unavailable:
        assert attempt.phase == "unknown" and attempt.reserved_ceiling_usd > 0
        assert usages == []
        assert state.settled_usd == 0 and state.reserved_usd > 0 and state.active_attempts == 1
    else:
        assert attempt.phase == "settled" and len(usages) == 1
        [usage] = usages
        assert usage.success is (failure_mode == "none")
        assert usage.error_type == (None if failure_mode == "none" else "LLMProtocolError")
        assert usage.input_tokens > 0 and usage.output_tokens > 0 and usage.total_cost_usd > 0
        assert (
            state.settled_usd == exact_usd(usage.total_cost_usd)
            and state.reserved_usd == 0
            and state.active_attempts == 0
        )
