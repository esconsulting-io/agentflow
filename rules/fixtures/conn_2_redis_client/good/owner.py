# path: agentflow_core/utils/redis_pool.py
import redis.asyncio as redis

POOL = redis.BlockingConnectionPool.from_url("redis://localhost", max_connections=20)
CLIENT = redis.Redis.from_pool(POOL)
