"""CONN-2/redis-incr: Redis INCR outside a pipeline (the key can be left without a TTL)."""

from __future__ import annotations

import ast

from rules._ast import call_name, receiver
from rules.engine.api import Rule, SourceFile, Visitor


def check(file: SourceFile):
    for node in file.of(ast.Call):
        owner = receiver(node.func)
        if call_name(node.func) in {"incr", "incrby"} and owner and "pipe" not in owner.lower():
            yield node.lineno, f"{ast.unparse(node.func)}(...)"


RULE = Rule(
    id="CONN-2/redis-incr",
    title="Redis INCR outside a pipeline",
    detector=Visitor(check),
    mode="block",
    fix=(
        "Create the counter and its TTL atomically: `pipeline.incr(key).expire(key, ttl)` in one transaction (or a "
        "registered Lua script). A bare INCR leaves a key without TTL if the process dies."
    ),
    example="agentflow_core/memory/sleep_time.py:469",
)
