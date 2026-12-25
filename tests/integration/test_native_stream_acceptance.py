"""An accepted native stream is one paid attempt, even before its first public delta."""

import asyncio
import json
from uuid import uuid4

import httpx
import pytest
import sqlalchemy as sa

from agentflow_core.catalog_authoring.agent_catalog_store import AgentCatalogStore
from agentflow_core.database.connection import get_async_session, get_database
from tests.fixtures.provider_http import block_external_provider_http  # noqa: F401
from tests.integration.test_agent_lab_durable_dispatch import fake_lab_provider  # noqa: F401
from tests.integration.test_chat_turn_admission import _events, _run_row, chat  # noqa: F401

pytestmark = [
    pytest.mark.integration,
    pytest.mark.database,
    pytest.mark.usefixtures("block_external_provider_http"),
    pytest.mark.prepared_catalog("OPENAI_API_KEY"),
]


@pytest.mark.parametrize("failure_mode", ["first-event-error", "after-start-error", "idle-after-start"])
async def test_accepted_native_error_never_reopens_generation(chat, fake_lab_provider, monkeypatch, failure_mode):  # noqa: F811
    client, agent_id, conversation_id = chat
    monkeypatch.setenv("ANTHROPIC_API_KEY", "local-accepted-stream-key")
    monkeypatch.setattr("agentflow_core.config.settings.LLM_STREAM_RETRY_BASE_DELAY", 0.001)
    monkeypatch.setattr("agentflow_core.config.settings.LLM_STREAM_RETRY_MAX_DELAY", 0.001)
    monkeypatch.setattr("agentflow_core.config.settings.LLM_STREAM_RETRY_MAX_ATTEMPTS", 2)
    monkeypatch.setattr("agentflow_core.config.settings.LLM_STREAM_IDLE_TIMEOUT", 0.02)
    await AgentCatalogStore(await get_database()).update_agent(
        agent_id, {"llm_config": {"model": "anthropic/claude-sonnet-4-6"}}
    )
    requests = []
    stalled_bodies = []

    class StalledBody(httpx.AsyncByteStream):
        closed = False

        def __init__(self, content):
            self.content = content

        async def __aiter__(self):
            yield self.content
            await asyncio.Event().wait()

        async def aclose(self):
            self.closed = True

    def transport(request):
        requests.append(request)
        assert request.url.path == "/v1/messages"
        events = []
        if failure_mode != "first-event-error":
            events.append(
                {
                    "type": "message_start",
                    "message": {
                        "id": "msg_accepted",
                        "model": "claude-sonnet-4-6",
                        "usage": {"input_tokens": 11, "output_tokens": 0},
                    },
                }
            )
        if failure_mode != "idle-after-start":
            events.append({"type": "error", "error": {"type": "overloaded_error"}})
        content = "".join(f"event: {event['type']}\ndata: {json.dumps(event)}\n\n" for event in events)
        if failure_mode == "idle-after-start":
            body = StalledBody(content.encode())
            stalled_bodies.append(body)
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=body)
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            text=content,
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as provider:
        monkeypatch.setattr("agentflow_core.llm.providers.chat.get_shared_http_client", lambda: provider)
        message_id = str(uuid4())
        response = await client.post(
            f"/api/v1/agents/{agent_id}/chat",
            json={
                "message": "Answer once",
                "message_id": message_id,
                "conversation_id": conversation_id,
                "stream": True,
            },
        )
    assert response.status_code == 200, response.text
    assert len(requests) == 1, response.text  # Neither service-open retry nor the Agent's pre-output retry may resend.
    assert fake_lab_provider == []
    if failure_mode == "idle-after-start":
        assert len(stalled_bodies) == 1
        assert stalled_bodies[0].closed
    assert (await _run_row(conversation_id, message_id)).status == "failed"
    assert [event["content"]["error_type"] for event in _events(response) if event["type"] == "error"] == [
        "StreamIdleTimeout" if failure_mode == "idle-after-start" else "ProviderAcceptedStreamError"
    ]
    async with get_async_session() as session:
        attempts = (
            await session.execute(
                sa.text(
                    "SELECT phase,reserved_ceiling_usd FROM provider_attempt_evidence "
                    "WHERE evidence->'dispatch_evidence'->>'conversation_id'=:conversation"
                ),
                {"conversation": conversation_id},
            )
        ).all()
        assert len(attempts) == 1
        assert attempts[0].phase == "unknown"
        assert attempts[0].reserved_ceiling_usd > 0
        assert (
            await session.scalar(
                sa.text("SELECT count(*) FROM llm_usage_events WHERE conversation_id=:conversation"),
                {"conversation": conversation_id},
            )
            == 0
        )
