"""ERR-4/engine-hide-parameters: a SQLAlchemy engine created without ``hide_parameters=True``."""

from __future__ import annotations

import ast

from rules._ast import call_name
from rules.engine.api import PRODUCTION, Rule, Scope, SourceFile, Visitor

_ENGINE_FACTORIES = frozenset({"create_engine", "create_async_engine", "engine_from_config"})


def check(file: SourceFile):
    for node in file.of(ast.Call):
        if call_name(node.func) not in _ENGINE_FACTORIES:
            continue
        hidden = next((k.value for k in node.keywords if k.arg == "hide_parameters"), None)
        if not (isinstance(hidden, ast.Constant) and hidden.value is True):
            yield node.lineno, f"{call_name(node.func)}(...) without hide_parameters=True"


RULE = Rule(
    id="ERR-4/engine-hide-parameters",
    title="database engine that puts bound parameters in exception text",
    mode="block",
    waivers="none",
    detector=Visitor(check),
    scope=Scope(
        include=PRODUCTION.include,
        exclude=tuple(pattern for pattern in PRODUCTION.exclude if pattern != "agentflow_core/migrations/**")
        + ("agentflow_core/migrations/versions/**",),
    ),
    fix=(
        "Pass `hide_parameters=True` to `create_async_engine(...)` / `create_engine(...)`. SQLAlchemy otherwise "
        "copies every bound parameter (row content, prompts, tokens) into DBAPIError text, which reaches logs and "
        "error reports."
    ),
    example="agentflow_core/database/postgresql.py:242",
    rationale=(
        "Exception text from a database error is logged and sometimes returned. With parameters hidden it names the "
        "statement and the failure, never the values."
    ),
)
