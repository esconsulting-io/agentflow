"""
AgentFlow SDK - Sub-Agents

Building agent hierarchies with parent and child agents.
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

    agents = await api_get("/agents")
    master = next((a for a in agents if a.get("name") == "MainAgent"), None) or next(
        (a for a in agents if a.get("id")), None
    )
    if not master:
        raise RuntimeError("No agents found. Is the server seeded/started?")
    root_parent_id = master["id"]

    print("=" * 60)
    print("CREATING AGENT HIERARCHY (REAL ROUTES)")
    print("=" * 60)

    orchestrator = await api_post(
        f"/agent/{root_parent_id}/subagents",
        {
            "name": "ProjectManager",
            "description": "Orchestrates work between specialized sub-agents",
            "system_prompt": "You coordinate work between specialized assistants.",
            "enable_planning": True,
        },
    )
    orchestrator_id = orchestrator["id"]
    print(f"Created orchestrator: ProjectManager (ID: {orchestrator_id})")

    researcher = await api_post(
        f"/agent/{orchestrator_id}/subagents",
        {
            "name": "Researcher",
            "description": "Specializes in research",
            "system_prompt": "You are a research specialist.",
            "enable_retrieval": True,
        },
    )
    researcher_id = researcher["id"]

    writer = await api_post(
        f"/agent/{orchestrator_id}/subagents",
        {
            "name": "Writer",
            "description": "Specializes in writing",
            "system_prompt": "You are a writing specialist.",
        },
    )
    writer_id = writer["id"]

    analyst = await api_post(
        f"/agent/{orchestrator_id}/subagents",
        {
            "name": "Analyst",
            "description": "Specializes in analysis",
            "system_prompt": "You are a data analyst.",
        },
    )
    analyst_id = analyst["id"]

    print("\n" + "=" * 60)
    print("LISTING SUB-AGENTS")
    print("=" * 60)

    sub_agents = await api_get(f"/agent/{orchestrator_id}/subagents")
    print(f"Orchestrator has {len(sub_agents)} sub-agents:")
    for sa in sub_agents:
        print(f"  - {sa.get('name')}: {sa.get('description')}")

    print("\n" + "=" * 60)
    print("UPDATING SUB-AGENTS")
    print("=" * 60)

    await api_patch(
        f"/agent/{analyst_id}/config",
        {"llm_config": {"model": "openai/gpt-4o", "temperature": 0.3}},
    )
    print("Updated Analyst LLM config")

    print("\n" + "=" * 60)
    print("RUNNING SUB-AGENTS")
    print("=" * 60)

    response = await api_post(
        f"/agent/{researcher_id}/chat",
        {
            "message": "Give me 3 trends in renewable energy.",
            "conversation_id": str(uuid.uuid4()),
            "message_id": str(uuid.uuid4()),
            "stream": False,
        },
    )
    print(f"Researcher: {_extract_content(response.get('events', []))[:150]}...")

    print("\n" + "=" * 60)
    print("CLEANUP")
    print("=" * 60)

    for sub_id, sub_name in [
        (researcher_id, "Researcher"),
        (writer_id, "Writer"),
        (analyst_id, "Analyst"),
    ]:
        await api_delete(f"/agent/{sub_id}")
        print(f"Deleted sub-agent: {sub_name}")

    await api_delete(f"/agent/{orchestrator_id}")
    print("Deleted orchestrator: ProjectManager")

    await client.aclose()


if __name__ == "__main__":
    asyncio.run(main())
