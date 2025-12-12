"""
AgentFlow SDK - Streaming Responses

Real-time streaming for interactive applications.
"""

import asyncio
import agentflow as af


async def main():
    af.Client(endpoint="http://localhost:8000")
    
    # Create an agent
    agent = await af.Agent.create(
        name="StreamingAgent",
        system_prompt="You are a helpful assistant. Provide detailed responses.",
    )
    print(f"Created: {agent.name}\n")
    
    # =========================================================================
    # BASIC STREAMING
    # =========================================================================
    
    print("=" * 60)
    print("STREAMING RESPONSE")
    print("=" * 60)
    
    print("Question: Explain how photosynthesis works.\n")
    print("Response: ", end="", flush=True)
    
    # Stream=True returns an async generator
    stream = await agent.run(
        "Explain how photosynthesis works in 3-4 sentences.",
        stream=True,
    )
    
    # Iterate over chunks as they arrive
    async for chunk in stream:
        print(chunk, end="", flush=True)
    
    print("\n")  # Newline after streaming completes
    
    # =========================================================================
    # STREAMING WITH PROCESSING
    # =========================================================================
    
    print("=" * 60)
    print("STREAMING WITH PROCESSING")
    print("=" * 60)
    
    print("Counting characters as they stream...\n")
    
    char_count = 0
    word_count = 0
    
    stream = await agent.chat(
        "List 5 interesting facts about the ocean.",
        stream=True,
    )
    
    async for chunk in stream:
        char_count += len(chunk)
        word_count += len(chunk.split())
        print(chunk, end="", flush=True)
    
    print(f"\n\nStats: {char_count} characters, ~{word_count} words")
    
    # =========================================================================
    # STREAMING TO BUFFER
    # =========================================================================
    
    print("\n" + "=" * 60)
    print("STREAMING TO BUFFER")
    print("=" * 60)
    
    print("Collecting full response while streaming...\n")
    
    buffer = []
    stream = await agent.run(
        "What are 3 benefits of exercise?",
        stream=True,
    )
    
    async for chunk in stream:
        buffer.append(chunk)
        print(".", end="", flush=True)  # Progress indicator
    
    full_response = "".join(buffer)
    print(f"\n\nCollected {len(full_response)} characters")
    print(f"Preview: {full_response[:100]}...")
    
    # =========================================================================
    # NON-STREAMING COMPARISON
    # =========================================================================
    
    print("\n" + "=" * 60)
    print("NON-STREAMING (FOR COMPARISON)")
    print("=" * 60)
    
    print("Waiting for complete response...\n")
    
    # Without streaming, you wait for the full response
    response = await agent.chat(
        "What is the capital of France?",
        stream=False,  # Default is False
    )
    
    print(f"Response: {response}")
    
    # =========================================================================
    # CLEANUP
    # =========================================================================
    
    print("\n" + "=" * 60)
    print("CLEANUP")
    print("=" * 60)
    
    await agent.delete()
    print("Deleted agent")


if __name__ == "__main__":
    asyncio.run(main())
