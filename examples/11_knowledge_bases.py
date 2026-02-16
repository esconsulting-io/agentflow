"""
AgentFlow SDK - Knowledge Bases

Creating, managing, and searching knowledge bases.
Demonstrates how to integrate knowledge bases with agents.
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

    async def api_put(path: str, payload: dict | None = None):
        r = await client.put(path, json=payload)
        r.raise_for_status()
        return r.json()

    async def api_delete(path: str):
        r = await client.delete(path)
        r.raise_for_status()
        return r.json()

    # =========================================================================
    # LIST KNOWLEDGE BASES
    # =========================================================================
    
    print("=" * 70)
    print("LISTING KNOWLEDGE BASES")
    print("=" * 70)
    
    # List all available knowledge bases
    all_kbs = await api_get("/api/knowledge-bases")
    print(f"Found {len(all_kbs)} knowledge bases:")
    for kb in all_kbs:
        print(f"  - {kb.get('name')} (ID: {kb.get('id')})")
    
    # =========================================================================
    # GET A KNOWLEDGE BASE
    # =========================================================================
    
    print("\n" + "=" * 70)
    print("GETTING A KNOWLEDGE BASE")
    print("=" * 70)
    
    kb = None
    if all_kbs:
        kb_id = all_kbs[0].get("id")
        if kb_id:
            kb = await api_get(f"/api/knowledge-bases/{kb_id}")
            print(f"Retrieved: {kb.get('name')}")
            print(f"  Description: {kb.get('description')}")
            print(f"  File count: {kb.get('file_count')}")
            print(f"  Chunk count: {kb.get('chunk_count')}")
    else:
        print("No knowledge bases found. Create one first!")
    
    # =========================================================================
    # SEARCH A KNOWLEDGE BASE
    # =========================================================================
    
    print("\n" + "=" * 70)
    print("SEARCHING A KNOWLEDGE BASE")
    print("=" * 70)
    
    if kb and kb.get("id"):
        kb_id = kb["id"]
        results = await api_post(
            f"/api/knowledge-bases/{kb_id}/search",
            {"query": "What are the main features?", "limit": 5, "search_type": "hybrid"},
        )
        documents = results.get("documents", [])
        print(f"Found {len(documents)} results:")
        for i, doc in enumerate(documents, 1):
            chunk = doc.get("chunk", doc)
            content = (chunk.get("content") if isinstance(chunk, dict) else "") or ""
            score = doc.get("score", 0.0)
            print(f"\n  Result {i} (score: {score}):")
            print(f"    Content: {content[:150]}...")
    
    # =========================================================================
    # REGISTER KB WITH AGENT
    # =========================================================================
    
    print("\n" + "=" * 70)
    print("REGISTERING KB WITH AGENT")
    print("=" * 70)
    
    # This server does not expose POST /agents. Create a demo agent as a sub-agent.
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
            "name": "KBDemoAgent",
            "description": "Demo agent for KB-backed chat",
            "system_prompt": "You are a helpful assistant with access to company knowledge bases.",
            "enable_retrieval": True,
        },
    )
    agent_id = created["id"]
    print(f"Created agent: KBDemoAgent (ID: {agent_id})")

    # The real chat route supports knowledge_base_ids directly on the request.
    if kb and kb.get("id"):
        r = await api_post(
            f"/agent/{agent_id}/chat",
            {
                "message": "Using the knowledge base, summarize the main features.",
                "conversation_id": str(uuid.uuid4()),
                "message_id": str(uuid.uuid4()),
                "knowledge_base_ids": [kb["id"]],
                "stream": False,
            },
        )
        events = r.get("events", [])
        content = "".join(
            e.get("content", "")
            for e in events
            if e.get("type") == "content" and isinstance(e.get("content"), str)
        )
        print(f"\nKB-backed chat response (preview): {content[:300]}...")
    
    # =========================================================================
    # UPDATE KNOWLEDGE BASE
    # =========================================================================
    
    print("\n" + "=" * 70)
    print("UPDATING KNOWLEDGE BASE")
    print("=" * 70)
    
    if kb and kb.get("id"):
        kb_id = kb["id"]
        try:
            await api_put(
                f"/api/knowledge-bases/{kb_id}",
                {"description": "Updated description for the knowledge base", "tags": ["updated", "demo"]},
            )
            print("Updated KB description and tags")
        except httpx.HTTPStatusError as exc:
            print(f"Skipping KB update due to environment constraints: {exc.response.text}")

        files = await api_get(f"/api/knowledge-bases/{kb_id}/files")
        print(f"KB contains {len(files)} files:")
        for f in files[:5]:
            print(f"  - {f.get('filename') or f.get('document_id')}")

        docs = await api_get(f"/api/knowledge-bases/{kb_id}/documents")
        documents = docs.get("documents", []) if isinstance(docs, dict) else []
        print(f"KB contains {len(documents)} documents")
    
    # =========================================================================
    # CREATE KB FROM URL (if supported)
    # =========================================================================
    
    print("\n" + "=" * 70)
    print("CREATE KB FROM URL")
    print("=" * 70)
    
    print("URL-based KB creation is available via the REST endpoint:")
    print("  POST /api/knowledge-bases/create-from-url")
    
    # =========================================================================
    # CLEANUP
    # =========================================================================
    
    print("\n" + "=" * 70)
    print("CLEANUP")
    print("=" * 70)
    
    await api_delete(f"/agent/{agent_id}")
    print("Deleted demo agent")

    await client.aclose()


if __name__ == "__main__":
    asyncio.run(main())

