"""Rate limits keep their counts and leases after Redis loses its script cache."""

import asyncio
from pathlib import Path
import subprocess
import tempfile

import pytest
from redis.asyncio import Redis
from redis.exceptions import ConnectionError as RedisConnectionError

from agentflow_core.utils.rate_limit import (
    _RATE_LIMIT_INCREMENT_SCRIPT,
    exceeded_request_limit,
    increment_window_counter,
)
from agentflow_core.utils.redis_scripts import get_redis_script
from tests.fixtures.prerequisites import require_binary

pytestmark = pytest.mark.integration


@pytest.fixture
async def script_redis():
    binary = require_binary("redis-server", "script eviction requires a test-owned Redis process")
    with tempfile.TemporaryDirectory(prefix="af-scripts-", dir="/tmp") as directory:
        socket = Path(directory) / "redis.sock"
        process = subprocess.Popen(
            [binary, "--port", "0", "--unixsocket", str(socket), "--save", "", "--appendonly", "no"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            async with Redis.from_url(f"unix://{socket}", decode_responses=True) as client:
                async with asyncio.timeout(10):
                    while True:
                        assert process.poll() is None, "Disposable Redis exited before readiness"
                        try:
                            await client.ping()
                            break
                        except RedisConnectionError:
                            await asyncio.sleep(0.02)
                yield client
        finally:
            process.terminate()
            await asyncio.to_thread(process.wait, timeout=5)


async def test_rate_limits_reload_scripts_without_resetting_quota_or_ttl(script_redis):
    client = script_redis
    assert await increment_window_counter(client, "window", ttl_seconds=60) == 1
    assert (
        await exceeded_request_limit(client, "tenant", "principal", tenant_limit=3, principal_limit=1, ttl_seconds=60)
        == 0
    )
    await client.script_flush()
    assert await increment_window_counter(client, "window", ttl_seconds=60) == 2
    assert (
        await exceeded_request_limit(client, "tenant", "principal", tenant_limit=3, principal_limit=1, ttl_seconds=60)
        == 1
    )
    assert await client.mget("window", "tenant", "principal") == ["2", "1", "1"]
    assert 0 < await client.ttl("window") <= 60
    commands = await client.info("commandstats")
    assert commands.get("cmdstat_eval", {}).get("calls", 0) == 0
    assert commands["cmdstat_evalsha"]["calls"] >= 4


async def test_pipeline_preloads_missing_scripts_and_keeps_result_order(script_redis):
    client = script_redis
    script = get_redis_script(client, _RATE_LIMIT_INCREMENT_SCRIPT)
    assert script is get_redis_script(client, _RATE_LIMIT_INCREMENT_SCRIPT)
    await script(keys=["first"], args=[60])
    await client.script_flush()
    async with client.pipeline(transaction=False) as pipeline:
        await script(keys=["first"], args=[60], client=pipeline)
        await script(keys=["second"], args=[60], client=pipeline)
        assert await pipeline.execute() == [2, 1]
    assert await client.mget("first", "second") == ["2", "1"]
