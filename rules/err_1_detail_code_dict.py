"""ERR-1: one error envelope on the wire, built in one place (app.api_errors).

- ERR-1/detail-code-dict: ``detail={"code": ...}`` / ``detail={"error_code": ...}`` dict literals hand-build a second
  envelope inside ``HTTPException.detail``. Blocks: there are none left.
- ERR-1/error-code-header-read: reading ``X-AgentFlow-Error-Code`` as input. The header is an output copy of the
  envelope code; only the HTTPException adapter in agentflow_core/app/asgi.py reads it, to build that envelope.
"""

from __future__ import annotations

import ast

from rules.engine.api import PRODUCTION, Rule, SourceFile, Visitor

_CODE_KEYS = frozenset({"code", "error_code"})
_HEADER = "x-agentflow-error-code"
_HEADER_CONSTANT = "AGENTFLOW_ERROR_CODE_HEADER"


def _is_header_ref(node: ast.AST) -> bool:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value.lower() == _HEADER
    name = node.attr if isinstance(node, ast.Attribute) else getattr(node, "id", "")
    return name == _HEADER_CONSTANT


def detail_code_dicts(file: SourceFile):
    for node in file.of(ast.Call):
        for keyword in node.keywords:
            value = keyword.value
            if (
                keyword.arg == "detail"
                and isinstance(value, ast.Dict)
                and any(isinstance(key, ast.Constant) and key.value in _CODE_KEYS for key in value.keys)
            ):
                yield value.lineno, "detail= dict with a code key"


def header_reads(file: SourceFile):
    for node in file.of(ast.Call):
        func = node.func
        if isinstance(func, ast.Attribute) and func.attr == "get" and node.args and _is_header_ref(node.args[0]):
            yield node.lineno, "reads X-AgentFlow-Error-Code as input"
    for node in file.of(ast.Subscript):
        if isinstance(node.ctx, ast.Load) and _is_header_ref(node.slice):
            yield node.lineno, "reads X-AgentFlow-Error-Code as input"


RULES = [
    Rule(
        id="ERR-1/detail-code-dict",
        title="hand-built error envelope in HTTPException.detail",
        detector=Visitor(detail_code_dicts),
        fixtures="err_1_detail_code_dict",
        mode="block",
        waivers="none",
        fix="Raise `ApiError(status_code, code, message, details)` from app.api_errors instead of a coded `detail=`.",
        example="agentflow_core/app/api_errors.py",
        rationale="Clients parse one envelope; a second shape inside `detail` breaks them and splits the code space.",
    ),
    Rule(
        id="ERR-1/error-code-header-read",
        title="X-AgentFlow-Error-Code read as input",
        detector=Visitor(header_reads),
        fixtures="err_1_error_code_header_read",
        mode="block",
        waivers="none",
        scope=PRODUCTION.but(exclude=["agentflow_core/app/asgi.py"]),
        fix="Read the envelope `code` instead; the header is an output copy that only "
        "agentflow_core/app/asgi.py builds from.",
        example="agentflow_core/app/asgi.py",
        rationale="Treating an output header as input lets any upstream response forge the error code.",
    ),
]
