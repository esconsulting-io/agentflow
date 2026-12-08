# path: tests/unit/framework/test_example.py
import asyncio


async def test_waits_for_the_event():
    done = asyncio.Event()
    asyncio.get_running_loop().call_soon(done.set)
    await asyncio.wait_for(done.wait(), timeout=1)
    await asyncio.sleep(0)
    await asyncio.sleep(0.01)
