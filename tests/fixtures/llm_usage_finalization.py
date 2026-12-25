"""Capture the usage payload that ``record_llm_usage_event`` finalizes against an armed provider dispatch attempt."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any

import pytest

from agentflow_core.budget.provider_dispatch_attempt import ProviderDispatchAttempt
from agentflow_core.llm.billing import usage_recording


@dataclass(frozen=True)
class FinalizedUsage:
    attempt: ProviderDispatchAttempt
    payload: dict[str, Any]


def capture_dispatch_finalization(
    monkeypatch: pytest.MonkeyPatch, *, on_finalize: Callable[[], None] | None = None
) -> list[FinalizedUsage]:
    """Fake the accounting database at its public boundary and record each finalized usage payload.

    The fake ``prepare_provider_dispatch_finalization_in_session`` reports the outcome as already prepared, so
    ``record_llm_usage_event`` returns ``True`` without a projection insert or funder delivery. ``on_finalize``
    runs at that moment, for tests that check the order of side effects.
    """
    finalized: list[FinalizedUsage] = []

    async def prepare(_session: Any, attempt: ProviderDispatchAttempt, payload: dict[str, Any]) -> bool:
        finalized.append(FinalizedUsage(attempt=attempt, payload=payload))
        if on_finalize is not None:
            on_finalize()
        return False

    @asynccontextmanager
    async def begin():
        yield

    @asynccontextmanager
    async def session_factory():
        # The owned outcome transaction opens through ``begin()``; nothing is written, so it has nothing to commit.
        yield SimpleNamespace(begin=begin)

    async def get_database() -> Any:
        return SimpleNamespace(async_session_factory=session_factory)

    monkeypatch.setattr(usage_recording, "prepare_provider_dispatch_finalization_in_session", prepare)
    monkeypatch.setattr(usage_recording.connection, "get_database", get_database)
    return finalized
