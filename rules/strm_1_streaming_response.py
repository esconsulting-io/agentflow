"""STRM-1/streaming-response: every SSE response goes through ``create_sse_response``."""

from __future__ import annotations

import ast

from rules._ast import call_name
from rules.engine.api import PRODUCTION, Rule, SourceFile, Visitor


def check(file: SourceFile):
    for node in file.of(ast.Call):
        if call_name(node.func) == "StreamingResponse":
            yield node.lineno, f"{ast.unparse(node.func)}(...)"


RULE = Rule(
    id="STRM-1/streaming-response",
    title="StreamingResponse built outside agentflow_core/streaming/response.py",
    mode="block",
    detector=Visitor(check),
    scope=PRODUCTION.but(exclude=["agentflow_core/streaming/response.py"]),
    fix=(
        "Return `create_sse_response(...)` from agentflow_core.streaming.response: it holds "
        "the SSE slot lease, sets the "
        "headers and picks an explicit disconnect mode."
    ),
    example="agentflow_core/streaming/response.py:92",
)
