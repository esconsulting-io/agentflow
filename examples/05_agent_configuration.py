"""
AgentFlow SDK - Agent Configuration

Deep dive into LLM settings, capabilities, and knowledge bases.
"""

import asyncio
import os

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

    agents = await api_get("/agents")
    master = next((a for a in agents if a.get("name") in ("MasterAgent", "MainAgent")), None)
    if not master:
        raise RuntimeError("MasterAgent not found. Is the server seeded/started?")
    parent_agent_id = master["id"]

    # Create a demo agent via the real route: POST /agent/{agent_id}/subagents
    created = await api_post(
        f"/agent/{parent_agent_id}/subagents",
        {
            "name": "ConfiguredAgent",
            "description": "Demo agent for config updates",
            "system_prompt": "You are a helpful assistant.",
        },
    )
    agent_id = created["id"]

    print("=" * 60)
    print("LLM CONFIGURATION (REAL ROUTES)")
    print("=" * 60)

    await api_patch(
        f"/agent/{agent_id}/config",
        {
            "llm_config": {
                "model": "openai/gpt-4o",
                "temperature": 0.7,
                "max_tokens": 800,
            }
        },
    )
    print("Set llm_config on ConfiguredAgent")

    await api_patch(
        f"/agent/{agent_id}/config",
        {"llm_config": {"model": "openai/gpt-4o-mini", "temperature": 0.3, "max_tokens": 600}},
    )
    print("Switched to gpt-4o-mini and lowered temperature")

    print("\n" + "=" * 60)
    print("CAPABILITY OVERRIDES")
    print("=" * 60)

    await api_patch(
        f"/agent/{agent_id}/config",
        {
            "enable_planning": True,
            "enable_reasoning": True,
            "enable_reflection": False,
            "enable_retrieval": False,
        },
    )
    cfg = await api_get(f"/agent/{agent_id}/config")
    print(
        f"planning={cfg.get('enable_planning')}, reasoning={cfg.get('enable_reasoning')}, "
        f"reflection={cfg.get('enable_reflection')}, retrieval={cfg.get('enable_retrieval')}"
    )

    print("\n" + "=" * 60)
    print("KNOWLEDGE BASES (agent config accepts knowledge_bases: list[str])")
    print("=" * 60)

    kbs = await api_get("/knowledge-bases")
    if kbs:
        kb_id = kbs[0].get("id")
        if kb_id:
            await api_patch(
                f"/agent/{agent_id}/config",
                {"enable_retrieval": True, "knowledge_bases": [kb_id]},
            )
            print(f"Attached knowledge base to agent config: {kb_id}")
    else:
        print("No knowledge bases found; skipping knowledge_bases config update.")

    print("\n" + "=" * 60)
    print("CLEANUP")
    print("=" * 60)

    await api_delete(f"/agent/{agent_id}")
    print("Deleted: ConfiguredAgent")

    await client.aclose()


if __name__ == "__main__":
    asyncio.run(main())
