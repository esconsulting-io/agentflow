async def hit(redis, key: str, ttl: int) -> int:
    async with redis.pipeline(transaction=True) as pipe:
        count, _ = await pipe.incr(key).expire(key, ttl).execute()
    return count
