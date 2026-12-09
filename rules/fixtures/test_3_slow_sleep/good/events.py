# path: tests/unit/framework/test_example.py
import asyncio


async def test_waits_for_the_event():
    done = asyncio.Event()
    asyncio.get_running_loop().call_soon(done.set)
    await asyncio.wait_for(done.wait(), timeout=1)
    await asyncio.sleep(0)
    await asyncio.sleep(0.01)


SHORT_SECONDS = 0.01


async def test_short_named_sleep():
    await asyncio.sleep(SHORT_SECONDS)


def test_payload_duration_is_data():
    payload = {"duration_ms": 250, "elapsed": 3}
    assert payload["duration_ms"] == 250
    assert payload["elapsed"] > 0


def test_deadline_arithmetic_is_not_a_duration():
    loop = asyncio.new_event_loop()
    started_at = loop.time()
    deadline = started_at + 30
    assert started_at <= deadline <= started_at + 60
