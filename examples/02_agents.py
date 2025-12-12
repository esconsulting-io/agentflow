"""
af.AgentFlow SDK - af.Agent Lifecycle

Complete guide to creating, reading, updating, and deleting agents.
"""

import asyncio
import agentflow as af


async def main():
    af.Client(endpoint="http://localhost:8000")
    
    # =========================================================================
    # CREATE
    # =========================================================================
    
    print("=" * 60)
    print("CREATING AGENTS")
    print("=" * 60)
    
    # Basic agent
    agent = await af.Agent.create(
        name="ResearchAssistant",
        system_prompt="You are a research assistant specializing in technology.",
        description="Helps with tech research and analysis",
    )
    print(f"Created: {agent.name} (ID: {agent.id})")
    
    # af.Agent with capabilities enabled
    smart_agent = await af.Agent.create(
        name="SmartAnalyst",
        system_prompt="You are an analytical assistant with advanced reasoning.",
        enable_planning=True,
        enable_reasoning=True,
    )
    print(f"Created: {smart_agent.name} with planning and reasoning enabled")
    
    # =========================================================================
    # READ
    # =========================================================================
    
    print("\n" + "=" * 60)
    print("READING AGENTS")
    print("=" * 60)
    
    # Get by ID
    fetched = await af.Agent.get(agent.id)
    print(f"Fetched by ID: {fetched.name}")
    
    # Get by name
    fetched_by_name = await af.Agent.get("ResearchAssistant")
    print(f"Fetched by name: {fetched_by_name.name}")
    
    # List all agents
    all_agents = await af.Agent.list(limit=10)
    print(f"Total agents: {len(all_agents)}")
    for a in all_agents[:3]:
        print(f"  - {a.name}")
    
    # =========================================================================
    # UPDATE
    # =========================================================================
    
    print("\n" + "=" * 60)
    print("UPDATING AGENTS")
    print("=" * 60)
    
    # Method 1: Direct update call
    await agent.update(
        system_prompt="You are a senior research assistant with expertise in AI.",
        description="Expert AI research assistant",
    )
    print(f"Updated via update(): {agent.description}")
    
    # Method 2: Modify properties then save
    agent.system_prompt = "You are a world-class research assistant."
    await agent.save()
    print(f"Updated via save(): prompt now starts with '{agent.system_prompt[:40]}...'")
    
    # Update capabilities
    await agent.update(
        enable_retrieval=True,
        enable_reflection=True,
    )
    print(f"Enabled retrieval and reflection")
    
    # Update LLM configuration
    await agent.update(
        llm_config={
            "model": "openai/gpt-4o",
            "temperature": 0.7,
            "max_tokens": 2000,
        }
    )
    print(f"Updated LLM config")
    
    # =========================================================================
    # RUN / CHAT
    # =========================================================================
    
    print("\n" + "=" * 60)
    print("RUNNING AGENTS")
    print("=" * 60)
    
    # Simple chat
    response = await agent.chat("What are the latest trends in AI?")
    print(f"Response: {response[:100]}...")
    
    # run() is an alias for chat()
    response = await agent.run("Summarize that in one sentence.")
    print(f"Summary: {response[:100]}...")
    
    # =========================================================================
    # DELETE
    # =========================================================================
    
    print("\n" + "=" * 60)
    print("CLEANUP")
    print("=" * 60)
    
    await agent.delete()
    print(f"Deleted: ResearchAssistant")
    
    await smart_agent.delete()
    print(f"Deleted: SmartAnalyst")


if __name__ == "__main__":
    asyncio.run(main())

