"""
AgentFlow SDK - System Operations and Discovery

System health, info, and listing all agents/tools.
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

    # =========================================================================
    # SYSTEM HEALTH AND INFO
    # =========================================================================
    
    print("=" * 60)
    print("SYSTEM STATUS")
    print("=" * 60)
    
    # Check if API is reachable
    root = await api_get("/")
    print(f"API reachable: {root.get('status') == 'ok'}")
    print(f"API version: {root.get('version')}")

    health = await api_get("/health")
    print(f"\nHealth Status: {health.get('status')}")
    print(f"Timestamp: {health.get('timestamp')}")
    print("Component Checks:")
    for component, status in (health.get("checks") or {}).items():
        if isinstance(status, dict):
            print(f"  - {component}: {status.get('status', 'unknown')}")
        else:
            print(f"  - {component}: {status}")
    
    # Note: /system/info is not currently mounted in the main FastAPI app.
    # Use concrete endpoints instead.
    
    # =========================================================================
    # LIST ALL AGENTS
    # =========================================================================
    
    print("\n" + "=" * 60)
    print("ALL AGENTS")
    print("=" * 60)
    
    agents = await api_get("/agents")
    print(f"Found {len(agents)} agents:\n")

    for agent in agents[:10]:
        print(f"  {agent.get('name')}")
        print(f"    ID: {agent.get('id')}")
        print()
    
    # =========================================================================
    # LIST TOOLS ACROSS AGENTS
    # =========================================================================
    
    print("=" * 60)
    print("TOOLS ACROSS AGENTS")
    print("=" * 60)
    
    all_tools: list[dict] = []
    for agent in agents:
        agent_id = agent.get("id")
        if not agent_id:
            continue
        agent_tools = await api_get(f"/agent/{agent_id}/tools")
        for tool in agent_tools:
            all_tools.append({
                "agent_name": agent.get("name"),
                "name": tool.get("name"),
                "description": tool.get("description"),
            })

    print(f"Found {len(all_tools)} tools across agents:\n")
    for tool in all_tools[:15]:
        print(f"  - [{tool.get('agent_name')}] {tool.get('name')}: {tool.get('description')}")
    
    # =========================================================================
    # LIST TOOLS FOR SPECIFIC AGENT
    # =========================================================================
    
    print("=" * 60)
    print("TOOLS FOR SPECIFIC AGENT")
    print("=" * 60)
    
    if agents:
        first = agents[0]
        agent_tools = await api_get(f"/agent/{first.get('id')}/tools")
        print(f"Tools for {first.get('name')}: {len(agent_tools)}")
        for tool in agent_tools[:10]:
            print(f"  - {tool.get('name')}")
    
    # =========================================================================
    # LIST CONVERSATIONS
    # =========================================================================
    
    print("\n" + "=" * 60)
    print("CONVERSATIONS")
    print("=" * 60)
    
    conversations = await api_get("/api/conversations", params={"limit": 10, "offset": 0})
    convs = conversations.get("conversations", [])
    print(f"Found {len(convs)} conversations:\n")

    for conv in convs[:5]:
        print(f"  {conv.get('title') or 'Untitled'}")
        print(f"    ID: {conv.get('conversation_id')}")
        print()
    
    # =========================================================================
    # DETAILED CONVERSATION VIEW
    # =========================================================================
    
    if convs:
        print("=" * 60)
        print("CONVERSATION DETAILS")
        print("=" * 60)

        conv_id = convs[0].get("conversation_id")
        if conv_id:
            full = await api_get(f"/api/conversations/{conv_id}/timeline")
            msgs = full.get("messages", [])
            print(
                f"Conversation: {full.get('conversation', {}).get('title') or 'Untitled'}"
            )
            print(f"Messages: {len(msgs)}\n")
            for msg in msgs[:5]:
                role = (msg.get("role") or "").upper()
                content = msg.get("content") or ""
                content = content[:100] + "..." if len(content) > 100 else content
                print(f"  [{role}]: {content}")

    await client.aclose()


if __name__ == "__main__":
    asyncio.run(main())
