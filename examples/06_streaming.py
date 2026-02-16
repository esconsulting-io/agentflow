"""
AgentFlow SDK - Streaming Responses

Real-time streaming for interactive applications.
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

    client = httpx.AsyncClient(base_url=base_url, headers=headers, timeout=30.0)

    async def api_get(path: str, *, params: dict | None = None):
        r = await client.get(path, params=params)
        r.raise_for_status()
        return r.json()

    async def api_post(path: str, payload: dict | None = None):
        r = await client.post(path, json=payload)
        r.raise_for_status()
        return r.json()

    async def sse_post(path: str, payload: dict):
        async with client.stream("POST", path, json=payload, timeout=None) as r:
            r.raise_for_status()
            async for line in r.aiter_lines():
                if line.startswith("data: "):
                    yield line[6:]

    agents = await api_get("/agents")
    master = next((a for a in agents if a.get("name") == "MainAgent"), None) or next(
        (a for a in agents if a.get("id")), None
    )
    if not master:
        raise RuntimeError("No agents found. Is the server seeded/started?")
    parent_agent_id = master["id"]

    created = await api_post(
        f"/agent/{parent_agent_id}/subagents",
        {
            "name": "StreamingAgent",
            "description": "Demo agent for SSE streaming",
            "system_prompt": "You are a helpful assistant. Provide detailed responses.",
        },
    )
    agent_id = created["id"]
    print(f"Created: StreamingAgent (ID: {agent_id})\n")
    
    # =========================================================================
    # BASIC STREAMING
    # =========================================================================
    
    print("=" * 60)
    print("STREAMING RESPONSE")
    print("=" * 60)
    
    print("Question: Explain how photosynthesis works.\n")
    print("Response: ", end="", flush=True)
    
    payload = {
        "message": "Explain how photosynthesis works in 3-4 sentences.",
        "conversation_id": str(uuid.uuid4()),
        "message_id": str(uuid.uuid4()),
        "stream": True,
    }

    async for line in sse_post(f"/agent/{agent_id}/chat", payload):
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if event.get("type") == "content" and isinstance(event.get("content"), str):
            print(event["content"], end="", flush=True)
    
    print("\n")  # Newline after streaming completes
    
    # =========================================================================
    # STREAMING WITH PROCESSING
    # =========================================================================
    
    print("=" * 60)
    print("STREAMING WITH PROCESSING")
    print("=" * 60)
    
    print("Counting characters as they stream...\n")
    
    char_count = 0
    word_count = 0
    
    payload = {
        "message": "List 5 interesting facts about the ocean.",
        "conversation_id": str(uuid.uuid4()),
        "message_id": str(uuid.uuid4()),
        "stream": True,
    }

    async for line in sse_post(f"/agent/{agent_id}/chat", payload):
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if event.get("type") == "content" and isinstance(event.get("content"), str):
            chunk = event["content"]
            char_count += len(chunk)
            word_count += len(chunk.split())
            print(chunk, end="", flush=True)
    
    print(f"\n\nStats: {char_count} characters, ~{word_count} words")
    
    # =========================================================================
    # STREAMING TO BUFFER
    # =========================================================================
    
    print("\n" + "=" * 60)
    print("STREAMING TO BUFFER")
    print("=" * 60)
    
    print("Collecting full response while streaming...\n")
    
    buffer: list[str] = []
    payload = {
        "message": "What are 3 benefits of exercise?",
        "conversation_id": str(uuid.uuid4()),
        "message_id": str(uuid.uuid4()),
        "stream": True,
    }

    async for line in sse_post(f"/agent/{agent_id}/chat", payload):
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if event.get("type") == "content" and isinstance(event.get("content"), str):
            buffer.append(event["content"])
            print(".", end="", flush=True)  # Progress indicator
    
    full_response = "".join(buffer)
    print(f"\n\nCollected {len(full_response)} characters")
    print(f"Preview: {full_response[:100]}...")
    
    # =========================================================================
    # NON-STREAMING COMPARISON
    # =========================================================================
    
    print("\n" + "=" * 60)
    print("NON-STREAMING (FOR COMPARISON)")
    print("=" * 60)
    
    print("Waiting for complete response...\n")
    
    # Without streaming, you wait for the full response
    result = await api_post(
        f"/agent/{agent_id}/chat",
        {
            "message": "What is the capital of France?",
            "conversation_id": str(uuid.uuid4()),
            "message_id": str(uuid.uuid4()),
            "stream": False,
        },
    )
    events = result.get("events", [])
    content = "".join(
        e.get("content", "")
        for e in events
        if e.get("type") == "content" and isinstance(e.get("content"), str)
    )
    print(f"Response: {content}")
    
    # =========================================================================
    # CLEANUP
    # =========================================================================
    
    print("\n" + "=" * 60)
    print("CLEANUP")
    print("=" * 60)
    
    await client.delete(f"/agent/{agent_id}")
    print("Deleted agent")

    await client.aclose()


if __name__ == "__main__":
    asyncio.run(main())
