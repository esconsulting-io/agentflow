"""Computed Source for the prompt-data pipeline.

``compute()`` wraps a sync or async zero-arg callable as an awaitable so
non-GraphQL data (e.g. a contextvar read, a hash, an in-process computation)
can flow through the same pipeline as GraphQL sources.

Sync callables run on the default executor via ``asyncio.to_thread`` so the
pipeline never blocks the event loop on a slow-but-pure-Python computation.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
import inspect
from typing import TypeVar

T = TypeVar("T")


def compute(fn: Callable[[], T] | Callable[[], Awaitable[T]]) -> Awaitable[T]:
    """Wrap a sync or async zero-arg callable as a Source for the pipeline."""
    if inspect.iscoroutinefunction(fn):
        return fn()
    return asyncio.to_thread(fn)  # type: ignore[arg-type]


__all__ = ["compute"]
