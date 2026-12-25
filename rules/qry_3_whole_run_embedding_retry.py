"""QRY-3/whole-run-embedding-retry: a retry wrapped around a whole multi-batch embedding call."""

from __future__ import annotations

import ast

from rules.engine.api import PRODUCTION, Rule, SourceFile, Visitor

# Calls that fan one logical request out to many provider batches.
_BATCHED_EMBEDDING_CALLS = frozenset({"embed_documents", "embed_queries"})
_RETRY_CALLS = frozenset({"execute_with_retry"})
_RETRY_DECORATORS = frozenset({"retry", "retry_decorator"})
_RETRY_LOOPS = frozenset({"AsyncRetrying", "Retrying"})


def _name(node: ast.expr) -> str:
    if isinstance(node, ast.Call):
        node = node.func
    if isinstance(node, ast.Attribute):
        return node.attr
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Subscript):  # retry_config["retry_decorator"]
        key = node.slice
        return key.value if isinstance(key, ast.Constant) and isinstance(key.value, str) else ""
    return ""


def _own_nodes(root: ast.AST):
    stack = list(ast.iter_child_nodes(root))
    while stack:
        node = stack.pop()
        yield node
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)):
            stack.extend(ast.iter_child_nodes(node))


def _calls_batched_embedding(root: ast.AST) -> bool:
    return any(isinstance(node, ast.Call) and _name(node.func) in _BATCHED_EMBEDDING_CALLS for node in _own_nodes(root))


def check(file: SourceFile):
    for node in file.of(ast.Call):
        if _name(node.func) in _RETRY_CALLS and node.args:
            target = node.args[0]
            if _name(target) in _BATCHED_EMBEDDING_CALLS or (
                isinstance(target, ast.Lambda) and _calls_batched_embedding(target)
            ):
                yield node.lineno, f"{ast.unparse(node.func)}({ast.unparse(target)}, ...)"
    for function in file.of(ast.FunctionDef, ast.AsyncFunctionDef):
        if any(_name(d) in _RETRY_DECORATORS for d in function.decorator_list) and _calls_batched_embedding(function):
            yield function.lineno, f"retry-decorated {function.name}() calls a batched embedding"
    for loop in file.of(ast.For, ast.AsyncFor):
        if _name(loop.iter) in _RETRY_LOOPS and _calls_batched_embedding(loop):
            yield loop.lineno, f"{_name(loop.iter)} loop around a batched embedding"


RULE = Rule(
    id="QRY-3/whole-run-embedding-retry",
    title="retry around a whole multi-batch embedding call",
    detector=Visitor(check),
    mode="block",
    scope=PRODUCTION,
    fix=(
        "Call `embed_documents` once and let the embedder retry each provider batch: construct it with "
        "`LiteLLMEmbedder(..., batch_retries=N)`. Only the failed batch is re-sent."
    ),
    example="agentflow_core/knowledge/embedders/litellm_embedder.py:368",
    rationale=(
        "`embed_documents` fans one request out to many provider batches. A retry around the whole call re-embeds "
        "(and re-bills) every batch that already succeeded, and re-takes the request's admission slot, when one batch "
        "hits a rate limit."
    ),
)
