"""
AgentFlow SDK - Quick Start

The simplest possible example using the REAL REST routes:
- Resolve an existing agent via GET /agents
- Chat via POST /agent/{agent_id}/chat (requires conversation_id + message_id)
"""

import asyncio
import os
import uuid

import httpx  # pyright: ignore[reportMissingImports]


async def main():
    base_url = os.getenv("AGENTFLOW_ENDPOINT", "http://localhost:8000")
    token = os.getenv("AGENTFLOW_TOKEN")
    headers: dict[str, str] = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"

    async with httpx.AsyncClient(base_url=base_url, headers=headers, timeout=120.0) as client:
        agents = (await client.get("/agents")).json()
        master = next((a for a in agents if a.get("name") == "MainAgent"), None) or next(
            (a for a in agents if a.get("id")), None
        )
        if not master:
            raise RuntimeError("No agents found. Is the server seeded/started?")

        agent_id = master["id"]
        conversation_id = str(uuid.uuid4())

        result = (
            await client.post(
                f"/agent/{agent_id}/chat",
                json={
                    "message": "Reply with only the number: 2 + 2",
                    "conversation_id": conversation_id,
                    "message_id": str(uuid.uuid4()),
                    "stream": False,
                },
            )
        ).json()
    events = result.get("events", [])
    content = "".join(
        e.get("content", "") for e in events if e.get("type") == "content" and isinstance(e.get("content"), str)
    )

    print(f"Agent: {master.get('name')} ({agent_id})")
    print(f"Response: {content or events}")


if __name__ == "__main__":
    asyncio.run(main())
