"""Small helpers for tools that stream live deltas and remain awaitable."""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from typing import Any

from agentflow_core.live_content import validate_live_stream_content_type


class AwaitableToolStream:
    """Wrap an async-iterator factory so direct tool calls can still be awaited.

    The Tool runtime consumes the async iterator and forwards each yielded
    progress/result chunk. Direct callers such as scheduled workers can simply
    ``await`` the wrapper and receive the final non-live payload.
    """

    def __init__(self, factory: Callable[[], AsyncIterator[Any]]) -> None:
        self._factory = factory

    def __aiter__(self) -> AsyncIterator[Any]:
        return self._factory()

    def __await__(self):
        return self.collect().__await__()

    async def collect(self) -> Any:
        result: Any = None
        async for chunk in self._factory():
            if validate_live_stream_content_type(chunk):
                continue
            result = chunk
        return result
