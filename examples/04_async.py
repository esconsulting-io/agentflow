"""Async client mirror: same surface, async/await semantics.

Use `AsyncAgentFlow` directly inside `asyncio.run` (notebooks, web servers,
worker tasks). The resource shapes are identical to the sync client.
"""

import asyncio

from agentflow import AsyncAgentFlow
from agentflow.events import TextDelta


async def main() -> None:
    async with AsyncAgentFlow.from_profile("default") as client:
        agent_id = {a.name: a.id for a in await client.agents.list()}["MainAgent"]
        result = await client.agents.run(
            agent=agent_id,
            message="One sentence summary of GDP.",
        )
        print(f"non-streamed: {result.text}\n")

        conv = await client.conversations.create(agent=agent_id)
        print(f"streamed (convo {conv.id}):")
        async for event in conv.stream("Repeat the summary in French."):
            if isinstance(event, TextDelta):
                print(event.text, end="", flush=True)
        print()


asyncio.run(main())
