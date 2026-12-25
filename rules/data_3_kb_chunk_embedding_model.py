"""DATA-3/kb-chunk-embedding-model: a ``kb_documents`` insert that does not record the vectors' embedding model."""

from __future__ import annotations

import ast
import re

from rules.engine.api import PRODUCTION, Rule, SourceFile, Visitor

_INSERT = re.compile(r"\bINSERT\s+INTO\s+kb_documents\b", re.IGNORECASE)


def check(file: SourceFile):
    for node in file.of(ast.Constant):
        if isinstance(node.value, str) and _INSERT.search(node.value) and "embedding_model" not in node.value:
            yield node.lineno, "INSERT INTO kb_documents without embedding_model"


RULE = Rule(
    id="DATA-3/kb-chunk-embedding-model",
    title="kb_documents insert without embedding_model",
    detector=Visitor(check),
    mode="block",
    scope=PRODUCTION,
    fix=(
        "Write chunks through `PGVectorDB(kb_id=..., embedding_model=...)`, which records the model (and the build's "
        "`kb_cache_fingerprint`) on every row; a hand-written insert lists `embedding_model` too."
    ),
    example="agentflow_core/knowledge/vectordb/pgvector_db.py:303",
    rationale=(
        "Cosine scores of vectors from different embedding models are meaningless. A row that does not record its "
        "model cannot be kept out of another model's probe, and no per-model partial HNSW index is possible."
    ),
)
