# path: framework/utils/redis_pool.py
import redis.asyncio as redis

POOL = redis.BlockingConnectionPool.from_url("redis://localhost", max_connections=20)
