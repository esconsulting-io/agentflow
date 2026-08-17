import asyncio
from concurrent.futures import ThreadPoolExecutor
import threading
import time

import pytest

from framework.models.executable import ExecutionContext
from framework.tools import tool as tool_module, tool_pool
from framework.tools.runtime_context import build_tool_runtime_context
from framework.tools.tool import Tool

pytestmark = [pytest.mark.unit]


@pytest.fixture(autouse=True)
def reset_tool_pools():
    _reset_pool_globals()
    yield
    _reset_pool_globals()


def _reset_pool_globals() -> None:
    for executor in (tool_pool._tool_executor, tool_pool._sandbox_tool_executor):
        if isinstance(executor, ThreadPoolExecutor):
            executor.shutdown(wait=False, cancel_futures=True)
    tool_pool._tool_executor = None
    tool_pool._sandbox_tool_executor = None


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


@pytest.mark.parametrize(
    ("accessor_name", "constant_name", "expected_workers", "thread_name_prefix"),
    [
        ("get_tool_executor", "TOOL_THREADPOOL_MAX_WORKERS", 7, "tool"),
        ("get_sandbox_tool_executor", "SANDBOX_TOOL_THREADPOOL_MAX_WORKERS", 3, "sandbox-tool"),
    ],
)
def test_tool_pool_singletons_use_configured_env_sizing(
    monkeypatch,
    accessor_name: str,
    constant_name: str,
    expected_workers: int,
    thread_name_prefix: str,
):
    _FakeExecutor.created = []
    monkeypatch.setattr(tool_pool, "ThreadPoolExecutor", _FakeExecutor)
    monkeypatch.setattr(tool_pool, constant_name, expected_workers)

    executor = getattr(tool_pool, accessor_name)()

    assert executor is _FakeExecutor.created[0]
    assert executor.max_workers == expected_workers
    assert executor.thread_name_prefix == thread_name_prefix


@pytest.mark.parametrize("accessor_name", ["get_tool_executor", "get_sandbox_tool_executor"])
def test_lazy_tool_pool_singletons_are_threadsafe(monkeypatch, accessor_name: str):
    _FakeExecutor.created = []
    monkeypatch.setattr(tool_pool, "ThreadPoolExecutor", _FakeExecutor)

    barrier = threading.Barrier(16)
    results = []

    def access_pool() -> None:
        barrier.wait()
        results.append(getattr(tool_pool, accessor_name)())

    threads = [threading.Thread(target=access_pool) for _ in range(16)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert len(_FakeExecutor.created) == 1
    assert len({id(executor) for executor in results}) == 1


@pytest.mark.asyncio
async def test_shutdown_resets_tool_pool_singletons():
    native = tool_pool.get_tool_executor()
    sandbox = tool_pool.get_sandbox_tool_executor()

    await tool_pool.shutdown_tool_pools(timeout=1.0)

    assert tool_pool.get_tool_executor() is not native
    assert tool_pool.get_sandbox_tool_executor() is not sandbox


@pytest.mark.asyncio
async def test_shutdown_timeout_does_not_block_event_loop():
    shutdown_started = threading.Event()

    class SlowExecutor:
        def shutdown(self, wait: bool = True, *, cancel_futures: bool = False) -> None:
            shutdown_started.set()
            if wait:
                time.sleep(0.2)

    tool_pool._tool_executor = SlowExecutor()

    started_at = time.monotonic()
    await tool_pool.shutdown_tool_pools(timeout=0.01)

    assert shutdown_started.is_set()
    assert time.monotonic() - started_at < 0.15
    assert tool_pool._tool_executor is None


@pytest.mark.asyncio
async def test_sync_tool_execution_uses_dedicated_pool_not_default_executor(monkeypatch):
    sentinel_executor = ThreadPoolExecutor(max_workers=1)
    seen_executors = []

    def sync_tool() -> str:
        return "ok"

    tool = Tool(name="dedicated_pool_probe", description="probe", func=sync_tool)
    context = ExecutionContext(call_id="call-1")
    loop = asyncio.get_running_loop()
    original_run_in_executor = loop.run_in_executor

    def fake_run_in_executor(executor, func, *args):
        seen_executors.append(executor)
        return original_run_in_executor(executor, func, *args)

    monkeypatch.setattr(tool_module, "get_tool_executor", lambda: sentinel_executor)
    monkeypatch.setattr(loop, "run_in_executor", fake_run_in_executor)
    try:
        result = await tool._execute_function_directly(
            {},
            context,
            build_tool_runtime_context(call_id="call-1"),
        )
    finally:
        sentinel_executor.shutdown(wait=True, cancel_futures=True)

    assert result == "ok"
    assert seen_executors == [sentinel_executor]
