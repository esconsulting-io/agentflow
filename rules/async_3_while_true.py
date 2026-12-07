"""ASYNC-3/while-true: a hand-rolled forever loop in a background worker (it can die silently or stall every tenant)."""

from __future__ import annotations

import ast

from rules.engine.api import Rule, Scope, SourceFile, Visitor


def check(file: SourceFile):
    for node in file.of(ast.While):
        if isinstance(node.test, ast.Constant) and node.test.value is True:
            yield node.lineno, "while True: in a worker"


RULE = Rule(
    id="ASYNC-3/while-true",
    title="unsupervised worker loop",
    detector=Visitor(check),
    scope=Scope(include=("app/lifespan.py", "framework/workers/**"), exclude=("framework/workers/supervision.py",)),
    mode="block",
    fix=(
        "Write one bounded pass and let the framework loop it: `run_per_tenant_poller(PerTenantPoller(...), names)` "
        "for per-tenant work or `run_periodic(...)` otherwise, started with `supervise('workers.<name>', ...)` "
        "(framework.workers.supervision; docs/supervised-workers.md)."
    ),
    example="framework/workers/outbox_worker.py",
    rationale=(
        "A bare loop that raises is gone for good, and one slow tenant stalls the rest; the supervisor restarts loops "
        "and gives each tenant its own timeout and backoff."
    ),
)
