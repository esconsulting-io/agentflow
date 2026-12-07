async def hit(redis, key: str) -> int:
    return await redis.incr(key)  # expect: CONN-2/redis-incr
