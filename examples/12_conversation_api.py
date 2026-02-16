"""
AgentFlow SDK - Conversation API (Canonical /api/conversations routes)

Demonstrates:
- Create conversation via /agent/{id}/chat
- List via GET /api/conversations
- Read timeline via GET /api/conversations/{id}/timeline
- Read LLM format via GET /api/conversations/{id}/llm-format
- Update title via PUT /api/conversations/{id}
- Delete via DELETE /api/conversations/{id}
"""

import asyncio
import os
import uuid

import httpx


async def main():
    base_url = os.getenv("AGENTFLOW_ENDPOINT", "http://localhost:8000")
    token = os.getenv("AGENTFLOW_TOKEN")
    headers: dict[str, str] = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"

    client = httpx.AsyncClient(base_url=base_url, headers=headers, timeout=120.0)

    async def api_get(path: str, *, params: dict | None = None):
        r = await client.get(path, params=params)
        r.raise_for_status()
        return r.json()

    async def api_post(path: str, payload: dict | None = None):
        r = await client.post(path, json=payload)
        r.raise_for_status()
        return r.json()

    async def api_put(path: str, payload: dict | None = None):
        r = await client.put(path, json=payload)
        r.raise_for_status()
        return r.json()

    async def api_delete(path: str):
        r = await client.delete(path)
        r.raise_for_status()
        return r.json()

    def _extract_content(events: list[dict]) -> str:
        return "".join(
            e.get("content", "")
            for e in events
            if e.get("type") == "content" and isinstance(e.get("content"), str)
        )

    agents = await api_get("/agents")
    parent = next((a for a in agents if a.get("name") == "MainAgent"), None) or next(
        (a for a in agents if a.get("id")), None
    )
    if not parent:
        raise RuntimeError("No agents found. Is the server seeded/started?")

    run_id = uuid.uuid4().hex[:8]
    created = await api_post(
        f"/agent/{parent['id']}/subagents",
        {
            "name": f"ConversationAPIAgent-{run_id}",
            "description": "Demo agent for canonical conversation APIs",
            "system_prompt": "You are concise and helpful.",
        },
    )
    agent_id = created["id"]
    conversation_id = str(uuid.uuid4())
    print(f"Created agent: {agent_id}")
    print(f"Conversation: {conversation_id}")

    first = await api_post(
        f"/agent/{agent_id}/chat",
        {
            "message": "My name is Jordan and I am planning a trip.",
            "conversation_id": conversation_id,
            "message_id": str(uuid.uuid4()),
            "stream": False,
        },
    )
    print(f"Turn 1 response: {_extract_content(first.get('events', []))[:140]}...")

    second = await api_post(
        f"/agent/{agent_id}/chat",
        {
            "message": "What did I just tell you my name is?",
            "conversation_id": conversation_id,
            "message_id": str(uuid.uuid4()),
            "stream": False,
        },
    )
    print(f"Turn 2 response: {_extract_content(second.get('events', []))[:140]}...")

    listing = await api_get("/api/conversations", params={"limit": 50, "offset": 0})
    convs = listing.get("conversations", [])
    match = next((c for c in convs if c.get("conversation_id") == conversation_id), None)
    if not match:
        raise RuntimeError("Created conversation not found in /api/conversations listing")
    print(f"Listed conversation title: {match.get('title')}")

    timeline = await api_get(f"/api/conversations/{conversation_id}/timeline")
    timeline_messages = timeline.get("messages", [])
    print(f"Timeline messages: {len(timeline_messages)}")

    llm_view = await api_get(f"/api/conversations/{conversation_id}/llm-format")
    llm_messages = llm_view.get("final_state", {}).get("messages", [])
    print(f"LLM-format messages: {len(llm_messages)}")

    updated = await api_put(
        f"/api/conversations/{conversation_id}",
        {"title": f"Example 13 Conversation {run_id}"},
    )
    print(f"Updated title success: {updated.get('success')}")

    deleted = await api_delete(f"/api/conversations/{conversation_id}")
    print(f"Deleted conversation: {deleted.get('success')}")

    await api_delete(f"/agent/{agent_id}")
    print("Deleted demo agent")
    await client.aclose()


if __name__ == "__main__":
    asyncio.run(main())

