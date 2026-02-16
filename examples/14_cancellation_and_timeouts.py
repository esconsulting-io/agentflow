"""
AgentFlow SDK - Cancellation and Timeouts

Demonstrates:
- Start streaming chat request
- Discover call_id from stream start event
- Inspect active calls via GET /cancel/active-calls
- Cancel execution via POST /cancel/{call_id}
"""

import asyncio
import json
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

    async def api_delete(path: str):
        r = await client.delete(path)
        r.raise_for_status()
        return r.json()

    async def sse_post(path: str, payload: dict):
        async with client.stream("POST", path, json=payload, timeout=None) as r:
            r.raise_for_status()
            async for line in r.aiter_lines():
                if line.startswith("data: "):
                    yield line[6:]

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
            "name": f"CancellationDemoAgent-{run_id}",
            "description": "Demo agent for cancellation flows",
            "system_prompt": "Follow user instructions exactly.",
        },
    )
    agent_id = created["id"]
    conversation_id = str(uuid.uuid4())
    print(f"Created agent: {agent_id}")

    state: dict[str, str | int | None] = {
        "call_id": None,
        "content_chunks": 0,
    }

    payload = {
        "message": (
            "Generate 200 numbered lines describing observability best practices. "
            "Use one sentence per line."
        ),
        "conversation_id": conversation_id,
        "message_id": str(uuid.uuid4()),
        "stream": True,
    }

    async def consume_stream():
        async for raw in sse_post(f"/agent/{agent_id}/chat", payload):
            try:
                event = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if event.get("type") == "start" and event.get("call_id") and not state["call_id"]:
                state["call_id"] = str(event["call_id"])
                print(f"Observed call_id: {state['call_id']}")
            if event.get("type") == "content" and isinstance(event.get("content"), str):
                state["content_chunks"] = int(state["content_chunks"] or 0) + 1
        return "stream_complete"

    stream_task = asyncio.create_task(consume_stream())

    for _ in range(30):
        if state["call_id"]:
            break
        await asyncio.sleep(0.25)

    if not state["call_id"]:
        await stream_task
        raise RuntimeError("Did not observe call_id from stream start event before completion")

    active = await api_get("/cancel/active-calls")
    print(f"Active calls count before cancel: {active.get('count')}")

    try:
        cancel_response = await api_post(f"/cancel/{state['call_id']}")
        print(f"Cancel requested: {cancel_response.get('success')}")
    except httpx.HTTPStatusError as exc:
        print(f"Cancel endpoint returned {exc.response.status_code}: {exc.response.text}")

    await asyncio.wait_for(stream_task, timeout=90.0)
    print(f"Stream ended after {state['content_chunks']} content chunks")

    after = await api_get("/cancel/active-calls")
    print(f"Active calls count after cancel: {after.get('count')}")

    await api_delete(f"/agent/{agent_id}")
    print("Deleted demo agent")
    await client.aclose()


if __name__ == "__main__":
    asyncio.run(main())

