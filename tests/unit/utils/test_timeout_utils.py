from concurrent.futures import ThreadPoolExecutor

import pytest

from framework.utils.timeout_utils import run_with_timeout

pytestmark = [pytest.mark.unit]


@pytest.mark.asyncio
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


@pytest.mark.asyncio
async def test_run_with_timeout_uses_explicit_executor_for_sync_work():
    pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="timeout-test")

    def sync_work() -> str:
        return "ok"

    try:
        assert await run_with_timeout(sync_work, timeout=1, wrap_errors=False, _executor=pool) == "ok"
    finally:
        pool.shutdown(wait=True, cancel_futures=True)
