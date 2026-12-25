"""CONN-2/redis-eval: inline Redis EVAL instead of a registered script."""

from __future__ import annotations

import ast

from rules._ast import call_name
from rules.engine.api import Rule, SourceFile, Visitor


def check(file: SourceFile):
    for node in file.of(ast.Call):
        # (script, numkeys, ...): two positional arguments, so not model.eval().
        if call_name(node.func) in {"eval", "evalsha"} and len(node.args) >= 2:
            yield node.lineno, f"{ast.unparse(node.func)}(...)"


RULE = Rule(
    id="CONN-2/redis-eval",
    title="inline Redis EVAL",
    mode="block",
    detector=Visitor(check),
    fix=(
        "Register Lua once with `redis.register_script(SCRIPT)` at module level and call the returned script object; "
        "it uses EVALSHA and reloads on NOSCRIPT."
    ),
    example="agentflow_core/utils/rate_limit.py:16",
)
