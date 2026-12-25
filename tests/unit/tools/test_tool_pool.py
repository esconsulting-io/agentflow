import asyncio
from concurrent.futures import ThreadPoolExecutor
import threading
import time

import pytest

from agentflow_core.tools import _execution, tool_pool
from agentflow_core.tools.runtime_context import build_tool_runtime_context
from agentflow_core.tools.tool import Tool


@pytest.fixture(autouse=True)
def reset_tool_pools():
    _reset_pool_globals()
    yield
    _reset_pool_globals()


def _reset_pool_globals() -> None:
    if isinstance(tool_pool._tool_executor, ThreadPoolExecutor):
        tool_pool._tool_executor.shutdown(wait=False, cancel_futures=True)
    tool_pool._tool_executor = None


class _FakeExecutor:
    created: list["_FakeExecutor"] = []

    def __init__(self, max_workers: int, thread_name_prefix: str) -> None:
        time.sleep(0.001)
        self.max_workers = max_workers
        self.thread_name_prefix = thread_name_prefix
        self.shutdown_calls: list[tuple[bool, bool]] = []
        self.created.append(self)

    def shutdown(self, wait: bool = True, *, cancel_futures: bool = False) -> None:
        self.shutdown_calls.append((wait, cancel_futures))


def test_tool_pool_singleton_uses_configured_env_sizing(monkeypatch):
    _FakeExecutor.created = []
    monkeypatch.setattr(tool_pool, "ThreadPoolExecutor", _FakeExecutor)
    monkeypatch.setattr(tool_pool, "TOOL_THREADPOOL_MAX_WORKERS", 7)

    executor = tool_pool.get_tool_executor()

    assert executor is _FakeExecutor.created[0]
    assert executor.max_workers == 7
    assert executor.thread_name_prefix == "tool"


def test_lazy_tool_pool_singleton_is_threadsafe(monkeypatch):
    _FakeExecutor.created = []
    monkeypatch.setattr(tool_pool, "ThreadPoolExecutor", _FakeExecutor)

    barrier = threading.Barrier(16)
    results = []

    def access_pool() -> None:
        barrier.wait()
        results.append(tool_pool.get_tool_executor())

    threads = [threading.Thread(target=access_pool) for _ in range(16)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert len(_FakeExecutor.created) == 1
    assert len({id(executor) for executor in results}) == 1


async def test_shutdown_resets_tool_pool_singletons():
    native = tool_pool.get_tool_executor()

    await tool_pool.shutdown_tool_pools(timeout=1.0)

    assert tool_pool.get_tool_executor() is not native


async def test_shutdown_timeout_does_not_block_event_loop():
    shutdown_started = threading.Event()
    release = threading.Event()

    class SlowExecutor:
        def shutdown(self, wait: bool = True, *, cancel_futures: bool = False) -> None:
            shutdown_started.set()
            if wait:
                release.wait()

    tool_pool._tool_executor = SlowExecutor()

    # The executor's shutdown stays blocked until `release`, so returning proves the pool gave up waiting.
    await tool_pool.shutdown_tool_pools(timeout=0.01)
    release.set()

    assert shutdown_started.is_set()
    assert tool_pool._tool_executor is None


async def test_sync_tool_execution_uses_dedicated_pool_not_default_executor(monkeypatch):
    sentinel_executor = ThreadPoolExecutor(max_workers=1)
    seen_executors = []

    def sync_tool() -> str:
        return "ok"

    tool = Tool(name="dedicated_pool_probe", description="probe", func=sync_tool)
    loop = asyncio.get_running_loop()
    original_run_in_executor = loop.run_in_executor

    def fake_run_in_executor(executor, func, *args):
        seen_executors.append(executor)
        return original_run_in_executor(executor, func, *args)

    monkeypatch.setattr(_execution, "get_tool_executor", lambda: sentinel_executor)
    monkeypatch.setattr(loop, "run_in_executor", fake_run_in_executor)
    try:
        result = await tool._execute_function_directly({}, build_tool_runtime_context(call_id="call-1"))
    finally:
        sentinel_executor.shutdown(wait=True, cancel_futures=True)

    assert result == "ok"
    assert seen_executors == [sentinel_executor]
