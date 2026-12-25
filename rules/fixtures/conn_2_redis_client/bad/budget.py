# path: agentflow_core/budget/escrow.py
import redis.asyncio as aioredis

pool = aioredis.BlockingConnectionPool.from_url("redis://localhost", max_connections=8)  # expect: CONN-2/redis-client
