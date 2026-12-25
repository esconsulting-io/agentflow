"""A hand-driven clock for the LLM service's stream timing and retry backoff."""

from __future__ import annotations

from collections.abc import Iterator
import contextlib
from datetime import datetime, timedelta, timezone

from agentflow_core.llm.llm_clock import LLMClock, use_llm_clock_for_testing


class FakeLLMClock:
    """Time moves only when the test advances it, or when the service sleeps.

    Use step sizes that are exact binary fractions (0.125, 0.25, ...) so the
    service's ``int(seconds * 1000)`` durations come out exact.
    """

    def __init__(self, start: float = 1000.0) -> None:
        self.now = start
        self.sleeps: list[float] = []

    def perf_counter(self) -> float:
        return self.now

    def utcnow(self) -> datetime:
        return datetime(2026, 1, 1, tzinfo=timezone.utc) + timedelta(seconds=self.now)

    def advance(self, seconds: float) -> None:
        self.now += seconds

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


@contextlib.contextmanager
def fake_llm_clock(start: float = 1000.0) -> Iterator[FakeLLMClock]:
    clock = FakeLLMClock(start)
    with use_llm_clock_for_testing(LLMClock(perf_counter=clock.perf_counter, sleep=clock.sleep, utcnow=clock.utcnow)):
        yield clock
