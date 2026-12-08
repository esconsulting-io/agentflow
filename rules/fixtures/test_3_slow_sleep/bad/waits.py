# path: tests/unit/framework/test_example.py
import asyncio
import time


async def test_sleeps():
    await asyncio.sleep(0.5)  # expect: TEST-3/slow-sleep
    time.sleep(1)  # expect: TEST-3/slow-sleep


def test_wall_clock():
    start = time.perf_counter()
    elapsed = time.perf_counter() - start
    assert elapsed < 1.0  # expect: TEST-3/slow-sleep
