"""
af.AgentFlow SDK - af.Agent Lifecycle

Complete guide to creating, reading, updating, and deleting agents.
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

    client = httpx.AsyncClient(base_url=base_url, headers=headers, timeout=30.0)

    async def api_get(path: str, *, params: dict | None = None):
        r = await client.get(path, params=params)
        r.raise_for_status()
        return r.json()

    async def api_post(path: str, payload: dict | None = None):
        r = await client.post(path, json=payload)
        r.raise_for_status()
        return r.json()

    async def api_patch(path: str, payload: dict | None = None):
        r = await client.patch(path, json=payload)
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

    async def _resolve_agent_id(name: str) -> str:
        agents = await api_get("/agents")
        if name == "MasterAgent":
            match = next(
                (a for a in agents if a.get("name") in ("MasterAgent", "MainAgent")),
                None,
            )
        else:
            match = next((a for a in agents if a.get("name") == name), None)
        if not match:
            raise RuntimeError(f"Agent not found: {name}")
        return match["id"]

    parent_agent_id = await _resolve_agent_id("MasterAgent")
    
    # =========================================================================
    # CREATE
    # =========================================================================
    
    print("=" * 60)
    print("CREATING AGENTS")
    print("=" * 60)
    
    # NOTE: This server does not expose POST /agents (top-level agent create).
    # Instead, create dynamic agents via POST /agent/{agent_id}/subagents.
    created = await api_post(
        f"/agent/{parent_agent_id}/subagents",
        {
            "name": "ResearchAssistant",
            "description": "Helps with tech research and analysis",
            "system_prompt": "You are a research assistant specializing in technology.",
        },
    )
    agent_id = created["id"]
    print(f"Created: ResearchAssistant (ID: {agent_id})")

    created2 = await api_post(
        f"/agent/{parent_agent_id}/subagents",
        {
            "name": "SmartAnalyst",
            "description": "Analytical assistant with planning enabled",
            "system_prompt": "You are an analytical assistant with advanced reasoning.",
            "enable_planning": True,
        },
    )
    smart_agent_id = created2["id"]
    print(f"Created: SmartAnalyst (ID: {smart_agent_id}) with planning enabled")
    
    # =========================================================================
    # READ
    # =========================================================================
    
    print("\n" + "=" * 60)
    print("READING AGENTS")
    print("=" * 60)
    
    # Get by ID
    fetched = await api_get(f"/agent/{agent_id}")
    print(f"Fetched by ID: {fetched.get('name')} ({fetched.get('id')})")
    
    # List all agents
    all_agents = await api_get("/agents")
    print(f"Total agents: {len(all_agents)}")
    for a in all_agents[:3]:
        print(f"  - {a.get('name')} ({a.get('id')})")
    
    # =========================================================================
    # UPDATE
    # =========================================================================
    
    print("\n" + "=" * 60)
    print("UPDATING AGENTS")
    print("=" * 60)
    
    await api_patch(
        f"/agent/{agent_id}/config",
        {
            "system_prompt": "You are a senior research assistant with expertise in AI.",
            "enable_retrieval": True,
            "enable_reflection": True,
            "llm_config": {
                "model": "openai/gpt-4o",
                "temperature": 0.7,
                "max_tokens": 800,
            },
        },
    )
    updated = await api_get(f"/agent/{agent_id}/config")
    print(
        "Updated via PATCH /agent/{id}/config: "
        f"retrieval={updated.get('enable_retrieval')}, reflection={updated.get('enable_reflection')}"
    )
    
    # =========================================================================
    # RUN / CHAT
    # =========================================================================
    
    print("\n" + "=" * 60)
    print("RUNNING AGENTS")
    print("=" * 60)
    
    conversation_id = str(uuid.uuid4())
    r1 = await api_post(
        f"/agent/{agent_id}/chat",
        {
            "message": "What are the latest trends in AI?",
            "conversation_id": conversation_id,
            "message_id": str(uuid.uuid4()),
            "stream": False,
        },
    )
    print(f"Response: {_extract_content(r1.get('events', []))[:120]}...")

    r2 = await api_post(
        f"/agent/{agent_id}/chat",
        {
            "message": "Summarize that in one sentence.",
            "conversation_id": conversation_id,
            "message_id": str(uuid.uuid4()),
            "stream": False,
        },
    )
    print(f"Summary: {_extract_content(r2.get('events', []))[:120]}...")
    
    # =========================================================================
    # DELETE
    # =========================================================================
    
    print("\n" + "=" * 60)
    print("CLEANUP")
    print("=" * 60)
    
    await api_delete(f"/agent/{agent_id}")
    print("Deleted: ResearchAssistant")

    await api_delete(f"/agent/{smart_agent_id}")
    print("Deleted: SmartAnalyst")

    await client.aclose()


if __name__ == "__main__":
    asyncio.run(main())

