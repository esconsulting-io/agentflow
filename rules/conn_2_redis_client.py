"""CONN-2/redis-client: Redis clients and pools are built only by
``agentflow_core/utils/redis_pool.build_redis_client``."""

from __future__ import annotations

import ast

from rules._ast import call_name, receiver
from rules.engine.api import PRODUCTION, Rule, SourceFile, Visitor

_REDIS_CLIENT_CLASSES = frozenset({"Redis", "StrictRedis", "ConnectionPool", "BlockingConnectionPool"})
_REDIS_CONSTRUCTORS = frozenset({"from_url", "from_pool"})


def check(file: SourceFile):
    for node in file.of(ast.Call):
        name = call_name(node.func)
        if name in _REDIS_CLIENT_CLASSES or (name in _REDIS_CONSTRUCTORS and "redis" in receiver(node.func).lower()):
            yield node.lineno, f"{ast.unparse(node.func)}(...)"


RULE = Rule(
    id="CONN-2/redis-client",
    title="Redis client or pool built outside the factory",
    detector=Visitor(check),
    mode="block",
    waivers="none",
    scope=PRODUCTION.but(exclude=["agentflow_core/utils/redis_pool.py"]),
    fix=(
        "Use get_shared_redis() for ordinary commands and get_blocking_redis() for BLPOP / XREAD BLOCK / pub-sub "
        "waits. A dedicated pool (the budget clients) calls build_redis_client(url, RedisClientLimits(...)), which "
        "always sets a bounded BlockingConnectionPool and socket, connect and health-check timeouts."
    ),
    example="agentflow_core/budget/escrow.py:22",
    rationale=(
        "redis.asyncio defaults to an unbounded pool with no socket timeout: one stalled Redis hangs every request "
        "that touches it and a burst opens connections without limit."
    ),
)
