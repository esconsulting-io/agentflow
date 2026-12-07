import redis.asyncio as redis

client = redis.Redis(host="localhost")  # expect: CONN-2/redis-client
other = redis.from_url("redis://localhost")  # expect: CONN-2/redis-client
