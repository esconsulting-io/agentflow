# path: agentflow_core/services/example_bounded_helper.py
import asyncio

_GATE = asyncio.Semaphore(4)


async def _resolve_bounded(ref, resolve):
    async with _GATE:
        return await resolve(ref)


async def resolve_all(refs, resolve):
    return await asyncio.gather(*(_resolve_bounded(ref, resolve) for ref in refs))
