"""Fixed-window counters used by HTTP and provider admission."""

from typing import Any

from agentflow_core.utils.redis_scripts import get_redis_script

_RATE_LIMIT_INCREMENT_SCRIPT = """
local count = redis.call("INCR", KEYS[1])
if count == 1 then
  redis.call("EXPIRE", KEYS[1], ARGV[1])
end
return count
"""


async def increment_window_counter(redis: Any, key: str, *, ttl_seconds: int) -> int:
    """Increment and expire a new bucket in one Redis command."""
    return int(await get_redis_script(redis, _RATE_LIMIT_INCREMENT_SCRIPT)(keys=[key], args=[ttl_seconds]))


_ADMIT_WITHIN_TENANT = """
for i = 1, 2 do
    if tonumber(redis.call("GET", KEYS[i]) or 0) >= tonumber(ARGV[i]) then
        return tonumber(ARGV[i])
    end
end
for i = 1, 2 do
    if redis.call("INCR", KEYS[i]) == 1 then
        redis.call("EXPIRE", KEYS[i], ARGV[3])
    end
end
return 0
"""


async def exceeded_request_limit(
    redis: Any, tenant_key: str, principal_key: str, *, tenant_limit: int, principal_limit: int, ttl_seconds: int
) -> int:
    """Charge both quotas on admission. A denied principal cannot drain shared tenant capacity."""
    return int(
        await get_redis_script(redis, _ADMIT_WITHIN_TENANT)(
            keys=[tenant_key, principal_key], args=[tenant_limit, principal_limit, ttl_seconds]
        )
    )
