import redis.asyncio as redis

client = redis.Redis(host="localhost")  # expect: CONN-2/redis-client
other = redis.from_url("redis://localhost")  # expect: CONN-2/redis-client
pool = redis.BlockingConnectionPool.from_url("redis://localhost")  # expect: CONN-2/redis-client
wrapped = redis.Redis.from_pool(pool)  # expect: CONN-2/redis-client
