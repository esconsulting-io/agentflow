from agentflow_core.utils.redis_pool import RedisClientLimits, build_redis_client, get_blocking_redis, get_shared_redis


async def shared():
    return await get_shared_redis()


async def blocking():
    return await get_blocking_redis()


def dedicated(url: str):
    limits = RedisClientLimits(
        max_connections=8, pool_timeout=1, socket_timeout=1, socket_connect_timeout=1, health_check_interval=0
    )
    return build_redis_client(url, limits)
