"""
AgentFlow SDK - System Operations and Discovery

System health, info, and listing all agents/tools.
"""

import asyncio
import agentflow as af


async def main():
    af.Client(endpoint="http://localhost:8000")
    
    # =========================================================================
    # SYSTEM HEALTH AND INFO
    # =========================================================================
    
    print("=" * 60)
    print("SYSTEM STATUS")
    print("=" * 60)
    
    # Check if API is reachable
    is_up = await af.System.ping()
    print(f"API reachable: {is_up}")
    
    if not is_up:
        print("API is not running. Start the server first.")
        return
    
    # Get API version
    version = await af.System.version()
    print(f"API version: {version}")
    
    # Get detailed health status
    health = await af.System.health()
    print(f"\nHealth Status: {health.status}")
    print(f"Timestamp: {health.timestamp}")
    print("Component Checks:")
    for component, status in health.checks.items():
        status_str = status.get("status", "unknown")
        print(f"  - {component}: {status_str}")
    
    # Get system info
    info = await af.System.info()
    print(f"\nSystem Info:")
    print(f"  Agents: {info.agent_count}")
    print(f"  Knowledge Bases: {info.kb_count}")
    print(f"  Capabilities: {list(info.capabilities.keys())}")
    
    # =========================================================================
    # LIST ALL AGENTS
    # =========================================================================
    
    print("\n" + "=" * 60)
    print("ALL AGENTS")
    print("=" * 60)
    
    # List all agents in the system
    agents = await af.Agent.list()
    print(f"Found {len(agents)} agents:\n")
    
    for agent in agents:
        capabilities = []
        if agent.config.enable_planning:
            capabilities.append("planning")
        if agent.config.enable_reasoning:
            capabilities.append("reasoning")
        if agent.config.enable_reflection:
            capabilities.append("reflection")
        if agent.config.enable_retrieval:
            capabilities.append("retrieval")
        
        cap_str = ", ".join(capabilities) if capabilities else "none"
        print(f"  {agent.name}")
        print(f"    ID: {agent.id}")
        print(f"    Description: {agent.description or 'N/A'}")
        print(f"    Capabilities: {cap_str}")
        print()
    
    # =========================================================================
    # LIST ALL TOOLS (GLOBAL)
    # =========================================================================
    
    print("=" * 60)
    print("ALL TOOLS (GLOBAL)")
    print("=" * 60)
    
    # List ALL tools across all agents
    all_tools = await af.Tool.list_all()
    print(f"Found {len(all_tools)} tools:\n")
    
    # Group by agent
    tools_by_agent: dict[str, list] = {}
    for tool in all_tools:
        agent_name = tool.agent_id or "Global"
        if agent_name not in tools_by_agent:
            tools_by_agent[agent_name] = []
        tools_by_agent[agent_name].append(tool)
    
    for agent_name, tools in sorted(tools_by_agent.items()):
        print(f"  {agent_name}:")
        for tool in tools:
            tags = ", ".join(tool.config.tags) if tool.config.tags else "none"
            print(f"    - {tool.name}: {tool.description or 'N/A'}")
            print(f"      Tags: {tags}")
        print()
    
    # =========================================================================
    # LIST TOOLS FOR SPECIFIC AGENT
    # =========================================================================
    
    print("=" * 60)
    print("TOOLS FOR SPECIFIC AGENT")
    print("=" * 60)
    
    if agents:
        # Get tools for the first agent
        first_agent = agents[0]
        agent_tools = await af.Tool.list(first_agent.id)
        print(f"Tools for {first_agent.name}: {len(agent_tools)}")
        for tool in agent_tools:
            print(f"  - {tool.name}")
    
    # =========================================================================
    # LIST CONVERSATIONS
    # =========================================================================
    
    print("\n" + "=" * 60)
    print("CONVERSATIONS")
    print("=" * 60)
    
    # List all conversations
    conversations = await af.Conversation.list(limit=10)
    print(f"Found {len(conversations)} conversations:\n")
    
    for conv in conversations[:5]:  # Show first 5
        title = conv.title or "Untitled"
        print(f"  {title}")
        print(f"    ID: {conv.id}")
        print(f"    Messages: {conv.message_count}")
        print()
    
    # =========================================================================
    # DETAILED CONVERSATION VIEW
    # =========================================================================
    
    if conversations:
        print("=" * 60)
        print("CONVERSATION DETAILS")
        print("=" * 60)
        
        # Get full conversation with messages
        conv = await af.Conversation.get(conversations[0].id)
        print(f"Conversation: {conv.title or 'Untitled'}")
        print(f"Messages: {conv.message_count}\n")
        
        for msg in conv.messages[:5]:  # Show first 5 messages
            role = msg.role.upper()
            content = msg.content[:100] + "..." if len(msg.content) > 100 else msg.content
            print(f"  [{role}]: {content}")
        
        if conv.message_count > 5:
            print(f"  ... and {conv.message_count - 5} more messages")


if __name__ == "__main__":
    asyncio.run(main())
