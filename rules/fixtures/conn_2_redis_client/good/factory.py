from framework.utils.redis_pool import get_redis_client


async def client():
    return await get_redis_client()
