# path: tests/integration/test_example.py
import asyncio


async def test_out_of_scope():
    await asyncio.sleep(1)
