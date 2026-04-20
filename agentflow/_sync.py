"""Sync wrapper helpers for the AgentFlow SDK.

The async client (`AsyncAgentFlow`) is the source of truth. The sync client
(`AgentFlow`) wraps each async method by submitting the coroutine to a private
event loop running on a background thread. This is the same pattern Stainless
generates for OpenAI/Anthropic.
"""

from __future__ import annotations

import asyncio
import atexit
from collections.abc import AsyncIterator, Iterator
import contextlib
import functools
import inspect
import threading
from typing import Any, TypeVar

T = TypeVar("T")


class _SyncBridge:
    """Owns one asyncio event loop on a background thread.

    Use `run()` to execute a coroutine and get its result, or `iter_async()` to
    iterate an async iterator from sync code.
    """

    def __init__(self) -> None:
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(
            target=self._run_forever,
            name="agentflow-sync-bridge",
            daemon=True,
        )
        self._thread.start()
        self._closed = False
        atexit.register(self.close)

    def _run_forever(self) -> None:
        asyncio.set_event_loop(self._loop)
        self._loop.run_forever()

    def run(self, coro: Any) -> Any:
        if self._closed:
            raise RuntimeError("Sync bridge is closed")
        future = asyncio.run_coroutine_threadsafe(coro, self._loop)
        return future.result()

    def iter_async(self, agen: AsyncIterator[T]) -> Iterator[T]:
        try:
            while True:
                try:
                    yield self.run(agen.__anext__())
                except StopAsyncIteration:
                    return
        finally:
            close = getattr(agen, "aclose", None)
            if close is not None:
                with contextlib.suppress(Exception):
                    self.run(close())

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._loop.call_soon_threadsafe(self._loop.stop)
        self._thread.join(timeout=2.0)
        with contextlib.suppress(Exception):
            self._loop.close()


class _SyncProxy:
    """Reflective sync proxy over an async resource.

    Wraps every public async method of `target` so it can be called synchronously
    via `bridge`. Sub-resources (attributes whose value is itself a `_Resource`)
    are wrapped recursively.
    """

    def __init__(self, target: Any, bridge: _SyncBridge) -> None:
        object.__setattr__(self, "_target", target)
        object.__setattr__(self, "_bridge", bridge)
        object.__setattr__(self, "_cache", {})

    def __getattr__(self, name: str) -> Any:
        if name.startswith("_"):
            raise AttributeError(name)
        cache = object.__getattribute__(self, "_cache")
        if name in cache:
            return cache[name]
        target = object.__getattribute__(self, "_target")
        bridge = object.__getattribute__(self, "_bridge")
        attr = getattr(target, name)
        wrapped = _wrap_attr(attr, bridge)
        if wrapped is not attr:
            cache[name] = wrapped
        return wrapped

    def __dir__(self) -> list[str]:
        return [n for n in dir(object.__getattribute__(self, "_target")) if not n.startswith("_")]

    def __repr__(self) -> str:
        target = object.__getattribute__(self, "_target")
        return f"_SyncProxy({target!r})"


def _wrap_attr(attr: Any, bridge: _SyncBridge) -> Any:
    if inspect.iscoroutinefunction(attr):

        @functools.wraps(attr)
        def coroutine_wrapper(*args: Any, **kwargs: Any) -> Any:
            return _wrap_value(bridge.run(attr(*args, **kwargs)), bridge)

        return coroutine_wrapper
    if inspect.isasyncgenfunction(attr):

        @functools.wraps(attr)
        def asyncgen_wrapper(*args: Any, **kwargs: Any) -> Iterator[Any]:
            return bridge.iter_async(attr(*args, **kwargs))

        return asyncgen_wrapper
    if _is_resource(attr):
        return _SyncProxy(attr, bridge)
    return attr


def _wrap_value(value: Any, bridge: _SyncBridge) -> Any:
    """Wrap async-flavored return values (resources, async iterators) for sync use."""
    if _is_resource(value):
        return _SyncProxy(value, bridge)
    if isinstance(value, AsyncIterator):
        return bridge.iter_async(value)
    return value


def _is_resource(value: Any) -> bool:
    return getattr(type(value), "_agentflow_resource", False)


__all__ = ["_SyncBridge", "_SyncProxy"]
