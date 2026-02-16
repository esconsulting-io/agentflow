"""
AgentFlow SDK - Multi-Turn Conversations

Managing conversation context across multiple interactions.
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
    master = next((a for a in agents if a.get("name") == "MainAgent"), None) or next(
        (a for a in agents if a.get("id")), None
    )
    if not master:
        raise RuntimeError("No agents found. Is the server seeded/started?")
    parent_agent_id = master["id"]

    created = await api_post(
        f"/agent/{parent_agent_id}/subagents",
        {
            "name": "ConversationAgent",
            "description": "Demo agent for multi-turn conversations",
            "system_prompt": """You are a helpful assistant with a good memory.
Remember details from earlier in the conversation and reference them when relevant.""",
        },
    )
    agent_id = created["id"]
    print(f"Created: ConversationAgent (ID: {agent_id})\n")
    
    # =========================================================================
    # BASIC CONVERSATION
    # =========================================================================
    
    print("=" * 60)
    print("MULTI-TURN CONVERSATION")
    print("=" * 60)
    
    # Start a conversation - the API returns a conversation_id
    # that maintains context across turns
    
    print("\nTurn 1:")
    print("User: My name is Alice and I'm learning Python.")
    conversation_id = str(uuid.uuid4())
    response1 = await api_post(
        f"/agent/{agent_id}/chat",
        {
            "message": "My name is Alice and I'm learning Python.",
            "conversation_id": conversation_id,
            "message_id": str(uuid.uuid4()),
            "stream": False,
        },
    )
    print(f"Agent: {_extract_content(response1.get('events', []))}\n")
    
    print("Turn 2:")
    print("User: What's a good first project for me?")
    response2 = await api_post(
        f"/agent/{agent_id}/chat",
        {
            "message": "What's a good first project for me?",
            "conversation_id": conversation_id,
            "message_id": str(uuid.uuid4()),
            "stream": False,
        },
    )
    print(f"Agent: {_extract_content(response2.get('events', []))}\n")
    
    print("Turn 3:")
    print("User: What's my name again?")
    response3 = await api_post(
        f"/agent/{agent_id}/chat",
        {
            "message": "What's my name again?",
            "conversation_id": conversation_id,
            "message_id": str(uuid.uuid4()),
            "stream": False,
        },
    )
    print(f"Agent: {_extract_content(response3.get('events', []))}\n")
    
    # =========================================================================
    # EXPLICIT CONVERSATION ID
    # =========================================================================
    
    print("=" * 60)
    print("EXPLICIT CONVERSATION TRACKING")
    print("=" * 60)
    
    # You can explicitly pass a conversation_id to maintain context
    # This is useful for:
    # - Resuming conversations later
    # - Managing multiple parallel conversations
    # - Integrating with your own conversation storage
    
    conversation_id = str(uuid.uuid4())
    print(f"Starting conversation: {conversation_id[:8]}...\n")
    
    print("Turn 1:")
    r1 = await api_post(
        f"/agent/{agent_id}/chat",
        {
            "message": "I'm planning a trip to Japan.",
            "conversation_id": conversation_id,
            "message_id": str(uuid.uuid4()),
            "stream": False,
        },
    )
    print(f"Agent: {_extract_content(r1.get('events', []))}\n")
    
    print("Turn 2:")
    r2 = await api_post(
        f"/agent/{agent_id}/chat",
        {
            "message": "What cities should I visit?",
            "conversation_id": conversation_id,
            "message_id": str(uuid.uuid4()),
            "stream": False,
        },
    )
    print(f"Agent: {_extract_content(r2.get('events', []))}\n")
    
    print("Turn 3:")
    r3 = await api_post(
        f"/agent/{agent_id}/chat",
        {
            "message": "How long should I spend in each?",
            "conversation_id": conversation_id,
            "message_id": str(uuid.uuid4()),
            "stream": False,
        },
    )
    print(f"Agent: {_extract_content(r3.get('events', []))}\n")
    
    # =========================================================================
    # PARALLEL CONVERSATIONS
    # =========================================================================
    
    print("=" * 60)
    print("PARALLEL CONVERSATIONS")
    print("=" * 60)
    
    # Same agent can handle multiple independent conversations
    conv_a = str(uuid.uuid4())
    conv_b = str(uuid.uuid4())
    
    print(f"Conversation A: {conv_a[:8]}...")
    print(f"Conversation B: {conv_b[:8]}...\n")
    
    # Start both conversations
    await api_post(
        f"/agent/{agent_id}/chat",
        {
            "message": "I want to learn about cooking.",
            "conversation_id": conv_a,
            "message_id": str(uuid.uuid4()),
            "stream": False,
        },
    )
    await api_post(
        f"/agent/{agent_id}/chat",
        {
            "message": "I want to learn about gardening.",
            "conversation_id": conv_b,
            "message_id": str(uuid.uuid4()),
            "stream": False,
        },
    )
    
    # Continue them independently
    response_a = await api_post(
        f"/agent/{agent_id}/chat",
        {
            "message": "What should I start with?",
            "conversation_id": conv_a,
            "message_id": str(uuid.uuid4()),
            "stream": False,
        },
    )
    response_b = await api_post(
        f"/agent/{agent_id}/chat",
        {
            "message": "What should I start with?",
            "conversation_id": conv_b,
            "message_id": str(uuid.uuid4()),
            "stream": False,
        },
    )
    
    print(f"Conv A (cooking): {_extract_content(response_a.get('events', []))[:100]}...")
    print(f"Conv B (gardening): {_extract_content(response_b.get('events', []))[:100]}...")
    
    # =========================================================================
    # STREAMING CONVERSATION
    # =========================================================================
    
    print("\n" + "=" * 60)
    print("STREAMING CONVERSATION")
    print("=" * 60)
    
    conv_stream = str(uuid.uuid4())
    
    print("User: Tell me a short story about a robot.\n")
    print("Agent: ", end="", flush=True)

    payload = {
        "message": "Tell me a short story about a robot in 2-3 sentences.",
        "conversation_id": conv_stream,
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
    
    print("\n\nUser: What was the robot's name?\n")
    print("Agent: ", end="", flush=True)
    
    payload = {
        "message": "What was the robot's name?",
        "conversation_id": conv_stream,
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
    
    print("\n")
    
    # =========================================================================
    # CLEANUP
    # =========================================================================
    
    print("=" * 60)
    print("CLEANUP")
    print("=" * 60)
    
    # List conversations via canonical route: GET /api/conversations
    conversations = await api_get("/api/conversations", params={"limit": 10, "offset": 0})
    convs = conversations.get("conversations", [])
    print(f"\nServer has {len(convs)} conversations (showing up to 3):")
    for c in convs[:3]:
        print(f"  - {c.get('conversation_id')}: {c.get('title')}")

    # Fetch full conversation via canonical route: GET /api/conversations/{conversation_id}/timeline
    full = await api_get(f"/api/conversations/{conversation_id}/timeline")
    msgs = full.get("messages", [])
    print(f"\nFetched conversation {conversation_id[:8]}... with {len(msgs)} messages")

    await api_delete(f"/agent/{agent_id}")
    print("Deleted agent")

    await client.aclose()


if __name__ == "__main__":
    asyncio.run(main())
