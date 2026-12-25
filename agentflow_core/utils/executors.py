"""Thread pools for blocking work, sized on purpose.

The asyncio default executor is ``min(32, cpu + 4)`` threads, shared by every ``asyncio.to_thread`` and
``run_in_executor(None, ...)`` in the process. Long S3 transfers used to sit in that pool beside token verification,
so a burst of uploads could stall authentication. Now:

- ``configure_default_executor(loop)`` sets the default pool to ``DEFAULT_EXECUTOR_MAX_WORKERS`` at startup;
- ``get_s3_executor()`` is a dedicated, bounded pool for S3 SDK calls (``S3_EXECUTOR_MAX_WORKERS``);
- JWKS lookups need no thread at all (``framework.security.jwks``).

``run_in_executor_with_context`` runs a sync callable on a given pool with the caller's contextvars (tenant, request,
trace), which ``loop.run_in_executor`` alone does not carry.

Cache contract: ``_s3_pool`` owns one pool per process, created on first use, bounded by its worker count, closed by
``shutdown_executors()`` at teardown (also the test reset).
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from concurrent.futures import Executor, ThreadPoolExecutor
import contextvars
import functools
import threading
from typing import TypeVar

from agentflow_core.config.settings import DEFAULT_EXECUTOR_MAX_WORKERS, S3_EXECUTOR_MAX_WORKERS

T = TypeVar("T")


class _S3Pool:
    """Owner of the dedicated S3 pool: created on first use under ``lock``, replaced only by ``shutdown``."""

    __slots__ = ("executor", "lock")

    def __init__(self) -> None:
        self.executor: ThreadPoolExecutor | None = None
        self.lock = threading.Lock()

    def get(self) -> ThreadPoolExecutor:
        executor = self.executor
        if executor is None:
            with self.lock:
                if self.executor is None:
                    self.executor = ThreadPoolExecutor(max_workers=S3_EXECUTOR_MAX_WORKERS, thread_name_prefix="s3")
                executor = self.executor
        return executor

    def shutdown(self) -> None:
        with self.lock:
            executor, self.executor = self.executor, None
        if executor is not None:
            executor.shutdown(wait=False, cancel_futures=True)


_s3_pool = _S3Pool()


def configure_default_executor(loop: asyncio.AbstractEventLoop) -> ThreadPoolExecutor:
    """Give ``loop`` a default executor of the configured size; returns it so teardown can shut it down."""
    executor = ThreadPoolExecutor(max_workers=DEFAULT_EXECUTOR_MAX_WORKERS, thread_name_prefix="default")
    loop.set_default_executor(executor)
    return executor


def get_s3_executor() -> ThreadPoolExecutor:
    """The dedicated pool for blocking S3 SDK calls."""
    return _s3_pool.get()


def shutdown_executors() -> None:
    """Stop the dedicated pools: queued work is dropped, running SDK calls finish on their threads."""
    _s3_pool.shutdown()


async def run_in_executor_with_context(executor: Executor, func: Callable[..., T], *args, **kwargs) -> T:
    """``func(*args, **kwargs)`` on ``executor``, with the caller's contextvars."""
    call = functools.partial(contextvars.copy_context().run, func, *args, **kwargs)
    return await asyncio.get_running_loop().run_in_executor(executor, call)
