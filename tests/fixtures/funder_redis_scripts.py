"""Intercept the Lua scripts a funder authority runs, at its Redis client.

Recovery tests inject failures and races at precise steps of a funder rebuild (BEGIN, PAGE, OPEN),
wrapping registered scripts on the authority's own client and leaving production functions in place.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

import pytest
from redis.asyncio.lock import Lock

from agentflow_core.utils.redis_scripts import get_redis_script

RunScript = Callable[[], Awaitable[Any]]
AroundScript = Callable[[str, list[Any], list[Any], RunScript], Awaitable[Any]]


def around_redis_scripts(monkeypatch: pytest.MonkeyPatch, authority: Any, around: AroundScript) -> Callable[[], None]:
    """Route registered scripts through ``around(script, keys, args, run)``.

    ``run()`` sends the script to Redis unchanged and returns its reply. Scripts the test does not care about should
    be passed straight to ``run()``. Returns a function that restores registration.
    """
    redis = authority.redis
    # A lock keeps the first scripts registered in this process for every later lock, so it must not keep these.
    Lock(redis, "register-lock-scripts")
    original = redis.register_script
    get_redis_script.cache_clear()

    def register(script: str):
        registered = original(script)

        async def execute(*, keys, args):
            return await around(script, list(keys), list(args), lambda: registered(keys=keys, args=args))

        return execute

    def restore():
        monkeypatch.setattr(redis, "register_script", original)
        get_redis_script.cache_clear()

    monkeypatch.setattr(redis, "register_script", register)
    return restore
