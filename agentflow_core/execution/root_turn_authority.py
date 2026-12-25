"""Bind or detach the current task from its root-turn lease."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from contextlib import contextmanager

from agentflow_core.database.job_control.root_turn_authority import RootTurnLease, _current_root_turn, current_root_turn


@contextmanager
def bind_root_turn(lease: RootTurnLease) -> Iterator[None]:
    """Bind in the consuming task, even when acquisition ran in a helper task.

    Request resources can be handed to a detached execution task. Restore the
    previous value rather than moving a ContextVar token between task contexts.
    """
    lease.check()
    previous = current_root_turn()
    if previous is not None and previous is not lease:
        raise ValueError("A root task cannot own two conversation turns")
    lease.owner_task = asyncio.current_task()
    _current_root_turn.set(lease)
    try:
        yield
    finally:
        _current_root_turn.set(previous)


@contextmanager
def detached_root_turn() -> Iterator[None]:
    """Write as an independent writer, outside any bound turn."""
    token = _current_root_turn.set(None)
    try:
        yield
    finally:
        _current_root_turn.reset(token)
