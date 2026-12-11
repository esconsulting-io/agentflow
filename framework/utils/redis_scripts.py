"""Registered Lua scripts shared by operations using the same Redis client."""

from functools import lru_cache
from typing import Any


@lru_cache(maxsize=128)
def get_redis_script(redis: Any, source: str) -> Any:
    """Register once per client and source, without network I/O.

    The returned script uses EVALSHA and reloads on NOSCRIPT. Passing a pipeline as
    its ``client`` queues the operation and lets Redis preload missing scripts before
    executing the pipeline. The bounded cache owns no connections; callers own clients.
    """
    return redis.register_script(source)
