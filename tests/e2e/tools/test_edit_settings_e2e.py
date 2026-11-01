"""Live MainAgent journey: the user asks for a chat appearance change, approves it, and the setting changes.

Requires a running AgentFlow API with a real LLM. The server is ``AGENTFLOW_E2E_BASE_URL`` (default
``http://localhost:8000``). ``edit_settings`` is a user-auth tool, so the request must carry a user bearer token:
``AGENTFLOW_E2E_BEARER_TOKEN`` (the dev auth bypass carries none, and the tool is then withheld from the turn). Locally,
a runtime session token issued by ``framework.services.runtime_session_service.issue_runtime_session`` for the server's
tenant works. The approval is granted through ``POST /api/v1/approvals/{id}/respond`` while the turn streams, exactly
as the chat UI does. Assertions are structural: the approved ``edit_settings`` call
succeeded, its validated arguments match the tool schema, and the user's stored settings changed.
"""

from __future__ import annotations

import asyncio
import json
import os
from typing import Any
import uuid

import httpx
import pytest

from tools.settings.edit_settings import edit_settings

pytestmark = [pytest.mark.e2e, pytest.mark.real_api, pytest.mark.live]

_BASE_URL = os.environ.get("AGENTFLOW_E2E_BASE_URL", "http://localhost:8000").rstrip("/")
_BEARER_TOKEN = os.environ.get("AGENTFLOW_E2E_BEARER_TOKEN")
_TURN_TIMEOUT_SECONDS = 240.0
_BACKGROUND = "#0b1f3a"


def _headers() -> dict[str, str]:
    if not _BEARER_TOKEN:
        pytest.fail("edit_settings E2E requires AGENTFLOW_E2E_BEARER_TOKEN: the tool needs user auth")
    return {"Content-Type": "application/json", "Authorization": f"Bearer {_BEARER_TOKEN}"}


def _json_object(value: Any) -> Any:
    return json.loads(value) if isinstance(value, str) else value


async def _main_agent_id(client: httpx.AsyncClient) -> str:
    response = await client.get(f"{_BASE_URL}/api/v1/agents", headers=_headers())
    assert response.status_code == 200, response.text[:500]
    payload = response.json()
    agents = payload if isinstance(payload, list) else payload.get("agents", payload.get("data"))
    matches = [agent for agent in agents if agent.get("name") == "MainAgent"]
    assert len(matches) == 1
    return str(matches[0]["id"])


async def _chat_background(client: httpx.AsyncClient) -> str:
    response = await client.get(f"{_BASE_URL}/api/v1/settings", headers=_headers())
    assert response.status_code == 200, response.text[:500]
    return response.json()["settings"]["appearance"]["chatBackgroundCss"]


async def _approve_edit_settings(client: httpx.AsyncClient, approved: list[dict[str, Any]]) -> None:
    """Play the user: approve every pending ``edit_settings`` request until the turn ends."""
    while True:
        response = await client.get(
            f"{_BASE_URL}/api/v1/approvals/pending", params={"tool_name": "edit_settings"}, headers=_headers()
        )
        assert response.status_code == 200, response.text[:500]
        for request in response.json()["approvals"]:
            decision = await client.post(
                f"{_BASE_URL}/api/v1/approvals/{request['id']}/respond",
                json={"status": "approved", "reason": "E2E user approved the settings change"},
                headers=_headers(),
            )
            assert decision.status_code == 200, decision.text[:500]
            approved.append(request)
        await asyncio.sleep(1.0)


async def test_main_agent_changes_the_chat_background_after_approval() -> None:
    """Fails when an approved edit_settings call does not reach the stored user settings."""
    async with httpx.AsyncClient(timeout=httpx.Timeout(_TURN_TIMEOUT_SECONDS, connect=10.0)) as client:
        try:
            agent_id = await _main_agent_id(client)
        except httpx.ConnectError:
            pytest.fail(f"edit_settings E2E requires a running AgentFlow API at {_BASE_URL}")
        assert _BACKGROUND not in await _chat_background(client)

        approved: list[dict[str, Any]] = []
        approver = asyncio.create_task(_approve_edit_settings(client, approved))
        conversation_id: str | None = None
        root_succeeded = False
        body = {
            "message": f"Change my chat theme: set the chat background to the solid color {_BACKGROUND}.",
            "message_id": f"e2e_msg_{uuid.uuid4().hex[:12]}",
            "stream": True,
        }
        try:
            async with client.stream(
                "POST", f"{_BASE_URL}/api/v1/agent/{agent_id}/chat", json=body, headers=_headers()
            ) as response:
                assert response.status_code == 200, (await response.aread()).decode()[:500]
                async for line in response.aiter_lines():
                    if not line.startswith("data: "):
                        continue
                    event = json.loads(line[6:])
                    content = event.get("content")
                    if event.get("type") == "stream_accepted":
                        conversation_id = content["conversation_id"]
                    elif event.get("type") == "end" and event.get("parent_call_id") is None:
                        root_succeeded = isinstance(content, dict) and isinstance(content.get("result"), str)
        finally:
            approver.cancel()
            with pytest.raises(asyncio.CancelledError):
                await approver

        assert root_succeeded, "MainAgent turn did not reach a successful root END event"
        assert conversation_id is not None
        assert [request["conversation_id"] for request in approved] == [conversation_id]
        stored_background = await _chat_background(client)
        assert _BACKGROUND in stored_background

        timeline = await client.get(f"{_BASE_URL}/api/v1/conversations/{conversation_id}/timeline", headers=_headers())
        assert timeline.status_code == 200, timeline.text[:500]

    edits: dict[str, dict[str, Any]] = {}
    for timeline_message in timeline.json()["messages"]:
        for event in timeline_message.get("unifiedEvents", []):
            if event.get("call_name") != "edit_settings" and event["call_id"] not in edits:
                continue
            if event["type"] == "start":
                edits[event["call_id"]] = {"arguments": _json_object(event["content"].get("input")) or {}}
            elif event["type"] == "end":
                edits[event["call_id"]]["result"] = _json_object(event["content"])
    [edit] = edits.values()
    edit_settings.get().args_schema.model_validate(edit["arguments"])
    assert edit["arguments"]["scope"] == "user"
    assert {"path": "appearance.chatBackgroundCss", "value": stored_background} in edit["result"]["values"]
