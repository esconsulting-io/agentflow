"""QRY-3/slow-work-under-lock: no credential resolution, discovery or source re-verification while holding row locks."""

from __future__ import annotations

import ast
import re

from rules._ast import call_name
from rules.engine.api import PRODUCTION, Rule, SourceFile, Visitor

# Work that may call a remote service (secrets store, provider discovery, LLM) or is CPU-heavy (summary regrouping,
# citation expansion over a whole prefix). Holding a row lock across it stalls every writer of that row.
_SLOW = re.compile(
    r"^(resolve_litellm_credentials|expand_owned_citation_messages|_summary_groups_for_model|_get_platform_api_key"
    r"|acompletion|aembedding|[a-z_]*discover[a-z_]*|fetch_[a-z_]*models)$"
)


def _takes_lock(node: ast.AST) -> bool:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return "FOR UPDATE" in node.value.upper() or "FOR NO KEY UPDATE" in node.value.upper()
    if isinstance(node, ast.Call):
        name = call_name(node.func)
        return name == "with_for_update" or (name.startswith("_lock_") and name.endswith("_in_session"))
    return False


def _calls_in_order(body: list[ast.stmt]):
    """Every node of ``body`` in source order, without descending into nested functions or classes."""
    nested = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)
    stack: list[ast.AST] = [node for node in reversed(body) if not isinstance(node, nested)]
    while stack:
        node = stack.pop()
        yield node
        stack.extend(reversed([child for child in ast.iter_child_nodes(node) if not isinstance(child, nested)]))


def check(file: SourceFile):
    for function in file.of(ast.AsyncFunctionDef):
        locked = False
        for node in _calls_in_order(function.body):
            if not locked and _takes_lock(node):
                locked = True
            elif locked and isinstance(node, ast.Await) and isinstance(node.value, ast.Call):
                name = call_name(node.value.func)
                if _SLOW.match(name):
                    yield node.lineno, f"{name}(...) after a row lock in {function.name}"


RULE = Rule(
    id="QRY-3/slow-work-under-lock",
    title="remote or CPU-heavy work while holding a row lock",
    detector=Visitor(check),
    mode="block",
    waivers="none",
    scope=PRODUCTION,
    fix=(
        "Do the slow work first, against an unlocked snapshot, then take the lock only to compare a version "
        "(append_seq, structural_version, a fingerprint of what was read) and write; retry when it moved. Or split "
        "the function so the lock-holding transaction is its own function."
    ),
    example="agentflow_core/llm/tenant_default_models.py:173",
    rationale=(
        "A FOR UPDATE lock held across a secrets-store call, provider discovery or a summary regroup blocks every "
        "other writer of that row for the whole call, and a slow remote turns into a lock pile-up."
    ),
)
