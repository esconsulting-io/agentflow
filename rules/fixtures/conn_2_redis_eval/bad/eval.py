SCRIPT = "return redis.call('GET', KEYS[1])"


async def read(redis, key: str):
    return await redis.eval(SCRIPT, 1, key)  # expect: CONN-2/redis-eval
