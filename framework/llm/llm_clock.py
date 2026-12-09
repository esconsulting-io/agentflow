"""The clock and sleeper the LLM service reads.

Production always uses ``time.perf_counter`` and ``asyncio.sleep``. Tests swap
in a fake with ``use_llm_clock_for_testing`` so stream-span durations, idle
budgets and retry backoff are driven by the test instead of waited out.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Iterator
import contextlib
from contextvars import ContextVar
from dataclasses import dataclass
import time


@dataclass(frozen=True, slots=True)
class LLMClock:
    perf_counter: Callable[[], float] = time.perf_counter
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep


SYSTEM_LLM_CLOCK = LLMClock()

_CURRENT_LLM_CLOCK: ContextVar[LLMClock] = ContextVar("llm_clock", default=SYSTEM_LLM_CLOCK)


def llm_clock() -> LLMClock:
    """The clock in effect for the current context (the system clock outside tests)."""
    return _CURRENT_LLM_CLOCK.get()


@contextlib.contextmanager
def use_llm_clock_for_testing(clock: LLMClock) -> Iterator[LLMClock]:
    token = _CURRENT_LLM_CLOCK.set(clock)
    try:
        yield clock
    finally:
        _CURRENT_LLM_CLOCK.reset(token)
