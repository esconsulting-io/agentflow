"""DATA-3/kb-probe-embedding-space: a ``kb_documents`` distance probe that does not filter on ``embedding_model``."""

from __future__ import annotations

import ast
import re

from rules.engine.api import PRODUCTION, Rule, SourceFile, Visitor

_FROM_CHUNKS = re.compile(r"\bFROM\s+kb_documents\b", re.IGNORECASE)
_DISTANCE = re.compile(r"<=>|<->|<#>")


def _literal_text(node: ast.AST) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        return "".join(
            part.value for part in node.values if isinstance(part, ast.Constant) and isinstance(part.value, str)
        )
    return None


def check(file: SourceFile):
    joined = list(file.of(ast.JoinedStr))
    inside_fstrings = {id(part) for node in joined for part in node.values}
    for node in [*joined, *file.of(ast.Constant)]:
        if id(node) in inside_fstrings:
            continue
        text = _literal_text(node)
        if text and _FROM_CHUNKS.search(text) and _DISTANCE.search(text) and "embedding_model" not in text:
            yield node.lineno, "kb_documents distance probe without an embedding_model predicate"


RULE = Rule(
    id="DATA-3/kb-probe-embedding-space",
    title="kb_documents distance probe without embedding_model",
    detector=Visitor(check),
    mode="block",
    scope=PRODUCTION,
    fix=(
        "Add `AND embedding_model = <bound space>` to the probe's WHERE, binding the target's `embedding_space` "
        "(see `_semantic_chunk_cte` in agentflow_core/knowledge/vectordb/pgvector_db.py)."
    ),
    example="agentflow_core/knowledge/vectordb/pgvector_db.py:1055",
    rationale=(
        "A distance between vectors of different embedding models is meaningless. A probe that does not filter on "
        "the chunk's recorded model can rank another model's rows by that distance."
    ),
)
