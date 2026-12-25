"""ASYNC-3/tenant-loop: a worker walking tenants itself has no per-tenant timeout; one slow tenant stalls the rest."""

from __future__ import annotations

import ast

from rules._ast import call_name
from rules.engine.api import Rule, Scope, SourceFile, Visitor

_LOOPS = (ast.For, ast.AsyncFor, ast.While, ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)


def check(file: SourceFile):
    seen: set[int] = set()
    for loop in file.of(*_LOOPS):
        for node in ast.walk(loop):
            if isinstance(node, ast.Call) and call_name(node.func) == "tenant_context" and id(node) not in seen:
                seen.add(id(node))
                yield node.lineno, "tenant_context entered inside a loop: a hand-rolled per-tenant fan-out"


RULE = Rule(
    id="ASYNC-3/tenant-loop",
    title="hand-rolled per-tenant loop",
    detector=Visitor(check),
    scope=Scope(
        include=("agentflow_core/app/lifespan.py", "agentflow_core/workers/**"),
        exclude=("agentflow_core/workers/supervision.py",),
    ),
    mode="block",
    fix=(
        "Write the work for ONE tenant as `async def poll(tenant)` and run it through "
        "`run_per_tenant_poller(PerTenantPoller(..., tenant_timeout_seconds=...), names)`: the poller binds "
        "`tenant_context`, bounds the fan-out and gives every tenant its own required timeout and failure backoff "
        "(agentflow_core.workers.supervision; docs/supervised-workers.md)."
    ),
    example="agentflow_core/workers/outbox_worker.py",
    rationale=(
        "A worker that loops over tenants itself has no per-tenant deadline: one tenant whose database hangs stalls "
        "every tenant behind it (CQ-026). The poller is the one place that loop lives, with a timeout it requires."
    ),
)
