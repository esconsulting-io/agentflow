"""The eval improver runs on its code-pinned model, and tenants converge to it unless they chose their own."""

import json
from uuid import uuid4

import httpx
from httpx import AsyncClient
import pytest
from sqlalchemy import text

from agentflow_core.bootstrap.tenant_bootstrap import bootstrap_tenant
from agentflow_core.bundled.agents.eval_improver_agent import EVAL_IMPROVER_AGENT_ID, EVAL_IMPROVER_MODEL
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.database.connection import get_async_session
from agentflow_core.database.conversation_store import ConversationStore
from tests.fixtures.provider_http import block_external_provider_http  # noqa: F401
from tests.fixtures.tenant_model_policy import platform_model_policy, use_tenant_model_policy
from tests.integration.test_agent_lab_durable_dispatch import fake_lab_provider  # noqa: F401
from tests.integration.test_agent_portability import portable_api  # noqa: F401

pytestmark = [pytest.mark.integration, pytest.mark.database]


def _answer(body):
    events = [
        {
            "type": "message_start",
            "message": {
                "id": "msg_improver",
                "model": body["model"],
                "usage": {"input_tokens": 10, "output_tokens": 0},
            },
        },
        {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "No change."}},
        {"type": "content_block_stop", "index": 0},
        {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 3}},
        {"type": "message_stop"},
    ]
    return httpx.Response(
        200,
        headers={"content-type": "text/event-stream"},
        text="".join(f"event: {event['type']}\ndata: {json.dumps(event)}\n\n" for event in events),
    )


async def _improver_llm_config() -> dict:
    async with get_async_session() as session:
        return (
            await session.execute(text("SELECT llm_config FROM agents WHERE id = :id"), {"id": EVAL_IMPROVER_AGENT_ID})
        ).scalar_one()


async def _save_improver_llm_config(config: dict) -> None:
    async with get_async_session() as session:
        await session.execute(
            text("UPDATE agents SET llm_config = CAST(:config AS jsonb) WHERE id = :id"),
            {"config": json.dumps(config), "id": EVAL_IMPROVER_AGENT_ID},
        )
        await session.commit()


@pytest.mark.usefixtures("block_external_provider_http")
async def test_an_improver_turn_requests_the_pinned_model_at_the_provider(
    portable_api,  # noqa: F811
    fake_lab_provider,  # noqa: F811
    monkeypatch,
):
    """Fails if the improver's chat turn reaches the provider with any model but its pinned one, even on a tenant
    whose Default model is a cheaper one."""
    client, owner, _actor, db = portable_api
    monkeypatch.setenv("ANTHROPIC_API_KEY", "local-improver-key")
    use_tenant_model_policy(
        monkeypatch,
        platform_model_policy(
            enabled={EVAL_IMPROVER_MODEL, "openai/gpt-5.4-nano"}, default_model="openai/gpt-5.4-nano"
        ),
        tenant_id=owner.tenant_name,
    )
    conversation = await ConversationService.create_conversation(
        owner_user_id=owner.user_id, title="Improver model", agent_id=EVAL_IMPROVER_AGENT_ID
    )
    captured = []

    def transport(request):
        body = json.loads(request.content)
        captured.append((request.url.host, body))
        return _answer(body)

    async with AsyncClient(transport=httpx.MockTransport(transport)) as provider:
        monkeypatch.setattr("agentflow_core.llm.providers.chat.get_shared_http_client", lambda: provider)
        response = await client.post(
            f"/api/v1/agents/{EVAL_IMPROVER_AGENT_ID}/chat",
            json={
                "message": "Improve run 1.",
                "message_id": str(uuid4()),
                "conversation_id": conversation.id,
                "stream": True,
            },
        )
    assert response.status_code == 200, response.text
    assert "No change." in response.text, response.text
    assert [(host, body["model"]) for host, body in captured] == [
        ("api.anthropic.com", EVAL_IMPROVER_MODEL.removeprefix("anthropic/"))
    ]
    assert fake_lab_provider == []
    await ConversationStore(db).delete_conversation(conversation.id)


async def test_existing_tenants_converge_to_the_pinned_model_unless_they_chose_one(portable_api):  # noqa: F811
    """Fails if bootstrap leaves an unconfigured improver off its pinned model, or overwrites a tenant's choice."""
    _client, _owner, _actor, db = portable_api
    assert await _improver_llm_config() == {"model": EVAL_IMPROVER_MODEL}

    await _save_improver_llm_config({})
    await bootstrap_tenant(db)
    assert await _improver_llm_config() == {"model": EVAL_IMPROVER_MODEL}

    chosen = {"model": "openai/gpt-5.4", "reasoning": {"mode": "effort", "effort": "high"}}
    await _save_improver_llm_config(chosen)
    await bootstrap_tenant(db)
    assert await _improver_llm_config() == chosen
