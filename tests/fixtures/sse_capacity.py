"""Install an SSE admission state for one test through ``framework.streaming.capacity.sse_capacity``."""

from __future__ import annotations

import asyncio
import dataclasses

import pytest

from agentflow_core.streaming import capacity


def install_sse_capacity(
    monkeypatch: pytest.MonkeyPatch,
    *,
    semaphore: asyncio.Semaphore | None = None,
    fleet: int | None = None,
    per_tenant: int | None = None,
    per_user: int | None = None,
) -> capacity.SseCapacity:
    """Replace the process's SSE capacity with a fresh one: not shutting down, the given local semaphore, and the
    configured limits except those overridden here. Returns it so a test can inspect or flip its shutdown flag."""
    overrides = {
        name: value
        for name, value in (("fleet", fleet), ("per_tenant", per_tenant), ("per_user", per_user))
        if value is not None
    }
    limits = dataclasses.replace(capacity.SseCapacityLimits.from_settings(), **overrides)
    installed = capacity.SseCapacity(limits, semaphore=semaphore)
    monkeypatch.setattr(capacity, "sse_capacity", installed)
    return installed
