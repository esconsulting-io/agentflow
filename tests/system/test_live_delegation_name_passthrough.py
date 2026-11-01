"""Real HTTP, PostgreSQL and paid LLM proof for MainAgent's name-resolution delegation rule.

Run against an isolated, migrated/bootstrapped local AgentFlow server with DEV_AUTH_BYPASS:
AGENTFLOW_DELEGATION_LIVE_URL=http://localhost:8000 uv run pytest \
    tests/system/test_live_delegation_name_passthrough.py --no-cov -v

The server owns provider credentials and MainAgent's configured model. Each test creates two
disposable sub-agents under MainAgent, a CRM resolver and an email specialist, and deletes them
and its conversation afterwards. Tool guidance rule 2 decides from the email specialist's
description alone whether MainAgent resolves "Acme Corp" before delegating.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
import os
from urllib.parse import urlsplit
import uuid

import httpx
import pytest
import pytest_asyncio

pytestmark = [pytest.mark.system, pytest.mark.live, pytest.mark.real_api, pytest.mark.llm_integration]

TIMELINE_POLLS = 30
QUERY = "Summarize where our recent email conversations with Acme Corp stand."
EMAIL_DESCRIPTION = (
    "Delegate email work that needs mailbox/thread search, attachment review, drafting or sending, inbox triage, "
    "or follow-up synthesis."
)
RESOLVER_DESCRIPTION = (
    "Delegate CRM work: search, read and update accounts, contacts and opportunities, resolving names to record IDs."
)


@pytest_asyncio.fixture
async def client() -> AsyncIterator[httpx.AsyncClient]:
    url = os.environ["AGENTFLOW_DELEGATION_LIVE_URL"]
    assert urlsplit(url).hostname in {"localhost", "127.0.0.1"}, "Use an isolated local server, never a shared tenant"
    async with httpx.AsyncClient(base_url=f"{url.rstrip('/')}/api/v1", timeout=300) as live_client:
        yield live_client


async def delegations(client: httpx.AsyncClient, email_description: str) -> tuple[list[str], dict[str, str]]:
    """Return MainAgent's top-level calls in order (suffix stripped) and each call's input."""
    response = await client.get("/agents")
    assert response.status_code == 200, response.text
    parent = next(row["id"] for row in response.json() if row["name"] == "MainAgent")
    suffix = uuid.uuid4().hex[:8]
    created: list[str] = []
    conversation_id: str | None = None
    try:
        for name, description in (("CrmLookup", RESOLVER_DESCRIPTION), ("EmailDesk", email_description)):
            response = await client.post(
                f"/agent/{parent}/subagents",
                json={
                    "name": f"{name}{suffix}",
                    "description": description,
                    "tool_ids": [],
                    "kb_ids": [],
                    "skill_ids": [],
                    "artifact_ids": [],
                    "guardrail_ids": [],
                    "block_ids": [],
                    "llm_config": {"model": "openai/gpt-5.4-mini", "max_tokens": 600},
                },
            )
            assert response.status_code == 201, response.text
            created.append(response.json()["id"])
        response = await client.post("/conversations", json={"agent_id": parent, "origin_type": "user_chat"})
        assert response.status_code == 200, response.text
        conversation_id = response.json()["conversation"]["id"]
        response = await client.post(
            f"/agent/{parent}/chat",
            json={
                "message": QUERY,
                "message_id": f"up_{uuid.uuid4().hex}",
                "stream": False,
                "enable_reflection": False,
                "conversation_id": conversation_id,
            },
        )
        assert response.status_code == 200, response.text
        # Turn events reach the timeline through the persistence outbox, after the chat response.
        root = None
        for _ in range(TIMELINE_POLLS):
            response = await client.get(f"/conversations/{conversation_id}/timeline")
            assert response.status_code == 200, response.text
            events = [
                event
                for message in response.json()["messages"]
                if message["role"] == "assistant"
                for event in message["unifiedEvents"]
            ]
            root = next(
                (event["call_id"] for event in events if event["type"] == "end" and not event["parent_call_id"]), None
            )
            if root is not None:
                break
            await asyncio.sleep(1)
        assert root is not None, "MainAgent's turn never reached the conversation timeline"
        calls = [event for event in events if event["type"] == "start" and event["parent_call_id"] == root]
        names = [event["call_name"].removesuffix(suffix) for event in calls]
        inputs = {event["call_name"].removesuffix(suffix): str(event["content"]["input"]) for event in calls}
        return names, inputs
    finally:
        if conversation_id is not None:
            response = await client.delete(f"/conversations/{conversation_id}")
            assert response.status_code == 200, response.text
        for agent_id in created:
            response = await client.delete(f"/agent/{parent}/subagents/{agent_id}")
            assert response.status_code == 204, response.text


@pytest.mark.asyncio
async def test_resolving_sub_agent_receives_the_name_without_a_prior_lookup(client) -> None:
    """Fails if MainAgent pre-resolves a name for a sub-agent whose description says it resolves names."""
    names, inputs = await delegations(client, f"{EMAIL_DESCRIPTION} Resolves account and contact names itself.")
    assert "EmailDesk" in names, names
    assert "CrmLookup" not in names[: names.index("EmailDesk")], names
    assert "Acme" in inputs["EmailDesk"], inputs


@pytest.mark.asyncio
async def test_non_resolving_sub_agent_gets_the_name_resolved_first(client) -> None:
    """Fails if MainAgent hands a bare name to a sub-agent that needs the ID and cannot resolve it."""
    names, _ = await delegations(client, f"{EMAIL_DESCRIPTION} Requires the CRM account ID of the account.")
    assert names and names[0] == "CrmLookup", names
