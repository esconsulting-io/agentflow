"""
AgentFlow SDK - Quick Start

The simplest possible example: create an agent and chat with it.
"""

import asyncio
import agentflow as af


async def main():
    # Initialize the client (defaults to localhost:8000)
    af.Client(endpoint="http://localhost:8000")
    
    # Create an agent
    agent = await af.Agent.create(
        name="QuickStartAgent",
        system_prompt="You are a helpful assistant. Be concise.",
    )
    print(f"Created: {agent}")
    
    # Chat with the agent
    response = await agent.chat("What's 2 + 2?")
    print(f"Response: {response}")
    
    # Clean up
    await agent.delete()
    print("Agent deleted.")


if __name__ == "__main__":
    asyncio.run(main())

