"""CONN-2/redis-client: Redis clients and pools are built only by the bounded factories."""

from __future__ import annotations

import ast

from rules._ast import call_name, receiver
from rules.engine.api import PRODUCTION, Rule, SourceFile, Visitor

_REDIS_CLIENT_CLASSES = frozenset({"Redis", "StrictRedis", "ConnectionPool", "BlockingConnectionPool"})


def check(file: SourceFile):
    for node in file.of(ast.Call):
        name = call_name(node.func)
        if name in _REDIS_CLIENT_CLASSES or (name == "from_url" and "redis" in receiver(node.func).lower()):
            yield node.lineno, f"{ast.unparse(node.func)}(...)"


RULE = Rule(
    id="CONN-2/redis-client",
    title="Redis client or pool built outside the factories",
    mode="block",
    detector=Visitor(check),
    scope=PRODUCTION.but(exclude=["framework/utils/redis_pool.py", "framework/budget/**"]),
    fix=(
        "Get the client from framework.utils.redis_pool (bounded pool, socket timeouts). Only framework/budget/ builds "
        "its own dedicated pools."
    ),
    example="framework/utils/redis_pool.py:74",
)
