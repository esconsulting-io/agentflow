"""CONN-3/http-client: HTTP and AWS clients are built once, by a factory, not per call."""

from __future__ import annotations

import ast

from rules._ast import call_name, imported_names, receiver
from rules.engine.api import PRODUCTION, Rule, SourceFile, Visitor

# (module, constructor) pairs that open a network client. Type annotations are not counted, only calls.
_CONSTRUCTORS = frozenset(
    {("httpx", "AsyncClient"), ("httpx", "Client"), ("aiohttp", "ClientSession"), ("boto3", "client")}
    | {("boto3", "resource")}
)


def check(file: SourceFile):
    # `from httpx import AsyncClient [as C]` makes a bare `C(...)` a client construction.
    local = imported_names(file, _CONSTRUCTORS)
    for node in file.of(ast.Call):
        func = node.func
        if (receiver(func), call_name(func)) in _CONSTRUCTORS or (isinstance(func, ast.Name) and func.id in local):
            yield node.lineno, f"{ast.unparse(func)}(...)"


RULE = Rule(
    id="CONN-3/http-client",
    title="HTTP or AWS client built outside a factory",
    mode="block",
    detector=Visitor(check),
    scope=PRODUCTION.but(
        exclude=[
            "agentflow_core/utils/http_client.py",
            "agentflow_core/llm/http_client.py",
            "agentflow_core/llm/providers/bedrock_identity.py",
        ]
    ),
    fix=(
        "Get the client from a factory that sets timeouts, limits and lifetime: agentflow_core.utils.http_client for "
        "caller-owned HTTP clients, agentflow_core.llm.http_client for the shared LLM pool, "
        "agentflow_core.llm.providers.bedrock_identity for boto3. Do not construct httpx.AsyncClient/httpx.Client, "
        "aiohttp.ClientSession or boto3.client/resource per call."
    ),
    example="agentflow_core/llm/http_client.py:164",
)
