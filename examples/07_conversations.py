"""
AgentFlow SDK - Multi-Turn Conversations

Managing conversation context across multiple interactions.
"""

import asyncio
import uuid
import agentflow as af


async def main():
    af.Client(endpoint="http://localhost:8000")
    
    # Create an agent
    agent = await af.Agent.create(
        name="ConversationAgent",
        system_prompt="""You are a helpful assistant with a good memory.
Remember details from earlier in the conversation and reference them when relevant.""",
    )
    print(f"Created: {agent.name}\n")
    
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
    response1 = await agent.chat("My name is Alice and I'm learning Python.")
    print(f"Agent: {response1}\n")
    
    print("Turn 2:")
    print("User: What's a good first project for me?")
    response2 = await agent.chat("What's a good first project for me?")
    print(f"Agent: {response2}\n")
    
    print("Turn 3:")
    print("User: What's my name again?")
    response3 = await agent.chat("What's my name again?")
    print(f"Agent: {response3}\n")
    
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
    r1 = await agent.chat(
        "I'm planning a trip to Japan.",
        conversation_id=conversation_id,
    )
    print(f"Agent: {r1}\n")
    
    print("Turn 2:")
    r2 = await agent.chat(
        "What cities should I visit?",
        conversation_id=conversation_id,
    )
    print(f"Agent: {r2}\n")
    
    print("Turn 3:")
    r3 = await agent.chat(
        "How long should I spend in each?",
        conversation_id=conversation_id,
    )
    print(f"Agent: {r3}\n")
    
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
    await agent.chat("I want to learn about cooking.", conversation_id=conv_a)
    await agent.chat("I want to learn about gardening.", conversation_id=conv_b)
    
    # Continue them independently
    response_a = await agent.chat("What should I start with?", conversation_id=conv_a)
    response_b = await agent.chat("What should I start with?", conversation_id=conv_b)
    
    print(f"Conv A (cooking): {response_a[:100]}...")
    print(f"Conv B (gardening): {response_b[:100]}...")
    
    # =========================================================================
    # STREAMING CONVERSATION
    # =========================================================================
    
    print("\n" + "=" * 60)
    print("STREAMING CONVERSATION")
    print("=" * 60)
    
    conv_stream = str(uuid.uuid4())
    
    print("User: Tell me a short story about a robot.\n")
    print("Agent: ", end="", flush=True)
    
    stream = await agent.chat(
        "Tell me a short story about a robot in 2-3 sentences.",
        conversation_id=conv_stream,
        stream=True,
    )
    
    async for chunk in stream:
        print(chunk, end="", flush=True)
    
    print("\n\nUser: What was the robot's name?\n")
    print("Agent: ", end="", flush=True)
    
    stream = await agent.chat(
        "What was the robot's name?",
        conversation_id=conv_stream,
        stream=True,
    )
    
    async for chunk in stream:
        print(chunk, end="", flush=True)
    
    print("\n")
    
    # =========================================================================
    # CLEANUP
    # =========================================================================
    
    print("=" * 60)
    print("CLEANUP")
    print("=" * 60)
    
    await agent.delete()
    print("Deleted agent")


if __name__ == "__main__":
    asyncio.run(main())
