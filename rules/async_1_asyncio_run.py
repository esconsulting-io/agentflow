"""ASYNC-1/asyncio-run: library code never starts its own event loop."""

from __future__ import annotations

import ast

from rules._ast import call_name, receiver
from rules.engine.api import PRODUCTION, Rule, SourceFile, Visitor


def check(file: SourceFile):
    for node in file.of(ast.Call):
        if call_name(node.func) == "run" and receiver(node.func) == "asyncio":
            yield node.lineno, f"{ast.unparse(node.func)}(...)"


RULE = Rule(
    id="ASYNC-1/asyncio-run",
    title="asyncio.run outside a process entrypoint",
    mode="ratchet",
    detector=Visitor(check),
    scope=PRODUCTION.but(
        exclude=["framework/database/tenant_provisioning*", "framework/document_parsing/parser_worker.py"]
    ),
    fix=(
        "Library code is called from a running loop: make the function async and await it. Only process entrypoints "
        "(tenant_provisioning*.py, parser_worker.py) start an event loop."
    ),
    example="framework/database/tenant_provisioning_jobs.py:187",
)
