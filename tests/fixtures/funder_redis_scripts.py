"""Intercept the Lua scripts a funder authority runs, at its Redis client.

Recovery tests inject failures and races at precise steps of a funder rebuild (BEGIN, PAGE, OPEN). The rebuild sends
each step to Redis as one ``EVAL``, so the test wraps that call on the authority's own client and leaves every
production function in place.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

import pytest

RunScript = Callable[[], Awaitable[Any]]
AroundScript = Callable[[str, list[Any], list[Any], RunScript], Awaitable[Any]]


def around_redis_scripts(monkeypatch: pytest.MonkeyPatch, authority: Any, around: AroundScript) -> Callable[[], None]:
    """Route each ``EVAL`` on ``authority.redis`` through ``around(script, keys, args, run)``.

    ``run()`` sends the script to Redis unchanged and returns its reply. Scripts the test does not care about should
    be passed straight to ``run()``. Returns a function that puts the original ``eval`` back.
    """
    redis = authority.redis
    original = redis.eval

    async def eval_(script: str, numkeys: int, *keys_and_args: Any) -> Any:
        keys, args = list(keys_and_args[:numkeys]), list(keys_and_args[numkeys:])
        return await around(script, keys, args, lambda: original(script, numkeys, *keys_and_args))

    monkeypatch.setattr(redis, "eval", eval_)
    return lambda: monkeypatch.setattr(redis, "eval", original)
