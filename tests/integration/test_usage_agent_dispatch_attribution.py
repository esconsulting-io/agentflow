"""A funded native dispatch keeps its recorded agent identity through settlement/recovery."""

from decimal import Decimal
import json
from uuid import uuid4

import httpx
import pytest
import sqlalchemy as sa

from agentflow_core.budget.provider_dispatch_attempt import load_provider_dispatch_attempt
from agentflow_core.catalog_authoring.agent_catalog_store import AgentCatalogStore
from agentflow_core.database.connection import get_current_tenant, get_database
from agentflow_core.llm.billing import dispatch_admission
from agentflow_core.models.executable import EventMetadata
from agentflow_core.outbox_service import drain_outbox
from tests.integration.test_agent_lab_durable_dispatch import fake_lab_provider  # noqa: F401
from tests.integration.test_chat_turn_admission import chat  # noqa: F401

pytestmark = [pytest.mark.integration, pytest.mark.database]


async def test_native_dispatch_captures_agent_before_later_context_changes(chat, fake_lab_provider, monkeypatch):  # noqa: F811
    client, agent_id, conversation_id = chat
    database = await get_database()
    async with database.async_session_factory() as session:
        recorded_name = await session.scalar(sa.text("SELECT name FROM agents WHERE id=:id"), {"id": agent_id})
    model = "openrouter/anthropic/claude-sonnet-4.6"
    monkeypatch.setenv("OPENROUTER_API_KEY", "local-attribution-wire-key")
    await AgentCatalogStore(database).update_agent(agent_id, {"llm_config": {"model": model}})
    real_arm = dispatch_admission.arm_provider_dispatch_accounting
    dispatches = []

    async def arm(**kwargs):
        attempt = await real_arm(**kwargs)
        dispatches.append((attempt, kwargs["context"]))
        return attempt

    monkeypatch.setattr("agentflow_core.llm.billing.dispatch_admission.arm_provider_dispatch_accounting", arm)

    async def transport(request):
        assert request.url.host == "openrouter.ai"
        attempt, context = dispatches[-1]
        assert attempt.agent_attribution.agent_id == agent_id
        assert attempt.agent_attribution.agent_name == recorded_name
        # Extensions can update shared execution metadata while a request is in flight.
        # It is not authority to reattribute the already accepted provider request.
        context.metadata = EventMetadata(additional_data={"agent_id": "unrelated-agent", "agent_name": "Replacement"})
        chunks = [
            {"id": "gen-attribution", "choices": [{"index": 0, "delta": {"content": "Recorded identity."}}]},
            {"id": "gen-attribution", "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
            {
                "id": "gen-attribution",
                "choices": [],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5, "cost": 0.0001},
            },
        ]
        return httpx.Response(
            200,
            text="".join(f"data: {json.dumps(chunk)}\n\n" for chunk in chunks) + "data: [DONE]\n\n",
            headers={"content-type": "text/event-stream"},
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as provider:
        monkeypatch.setattr("agentflow_core.llm.providers.chat.get_shared_http_client", lambda: provider)
        result = await client.post(
            f"/api/v1/agents/{agent_id}/chat",
            json={
                "message": "Answer once.",
                "message_id": str(uuid4()),
                "conversation_id": conversation_id,
                "model": model,
                "stream": False,
            },
        )
    assert result.status_code == 200, result.text
    assert result.json().get("error") is None, result.text
    assert len(dispatches) == 1
    await drain_outbox()
    [attempt, _context] = dispatches[0]
    restored = await load_provider_dispatch_attempt(
        tenant_id=get_current_tenant(), attempt_id=attempt.attempt_id, usage_event_key=attempt.usage_event_key
    )
    assert restored.agent_attribution == attempt.agent_attribution
    async with database.async_session_factory() as session:
        row = (
            await session.execute(
                sa.text("SELECT agent_id,agent_name,total_cost_usd FROM llm_usage_events WHERE usage_event_key=:key"),
                {"key": attempt.usage_event_key},
            )
        ).one()
    assert row.agent_id == agent_id
    assert row.agent_name == recorded_name
    assert row.total_cost_usd == Decimal("0.0001")
