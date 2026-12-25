from concurrent.futures import ThreadPoolExecutor

from agentflow_core.utils.timeout_utils import run_with_timeout


async def test_run_with_timeout_forwards_executor_kwarg_to_function():
    def accepts_executor_kwarg(*, executor: str) -> str:
        return executor

    result = await run_with_timeout(
        accepts_executor_kwarg,
        timeout=1,
        wrap_errors=False,
        executor="business-value",
    )

    assert result == "business-value"


async def test_run_with_timeout_uses_explicit_executor_for_sync_work():
    pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="timeout-test")

    def sync_work() -> str:
        return "ok"

    try:
        assert await run_with_timeout(sync_work, timeout=1, wrap_errors=False, _executor=pool) == "ok"
    finally:
        pool.shutdown(wait=True, cancel_futures=True)


async def test_run_with_timeout_carries_the_callers_contextvars_into_the_thread():
    import contextvars

    tenant = contextvars.ContextVar("tenant", default=None)
    tenant.set("tenant-a")

    assert await run_with_timeout(tenant.get, timeout=5, wrap_errors=False) == "tenant-a"


async def test_s3_pool_is_dedicated_and_carries_contextvars():
    import contextvars
    import threading

    from agentflow_core.utils.executors import get_s3_executor, run_in_executor_with_context, shutdown_executors

    tenant = contextvars.ContextVar("tenant", default=None)
    tenant.set("tenant-b")
    try:
        name, value = await run_in_executor_with_context(
            get_s3_executor(), lambda: (threading.current_thread().name, tenant.get())
        )
    finally:
        shutdown_executors()
    assert name.startswith("s3")
    assert value == "tenant-b"
