"""ORG-2/re-export-shim: a module re-exports names it does not own, so importers bypass the defining module."""

from __future__ import annotations

import ast

from rules.engine.api import PRODUCTION, Rule, SourceFile, Visitor

# The public extension API and package facades re-export on purpose: they are the API.
EXEMPT = [
    "**/__init__.py",
    "agentflow_core/extensions/**",
    "agentflow_core/app/extension_api.py",
    "agentflow_core/app/extension_artifacts.py",
]


def _is_docstring(node: ast.stmt) -> bool:
    return isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str)


def _is_dunder_all(node: ast.stmt) -> bool:
    targets = node.targets if isinstance(node, ast.Assign) else [node.target] if isinstance(node, ast.AnnAssign) else []
    return bool(targets) and all(isinstance(target, ast.Name) and target.id == "__all__" for target in targets)


def _is_future_import(node: ast.stmt) -> bool:
    return isinstance(node, ast.ImportFrom) and node.module == "__future__"


def check(file: SourceFile):
    for node in file.of(ast.Import, ast.ImportFrom):
        for alias in node.names:
            if alias.asname is not None and alias.asname == alias.name:
                source = f"from {node.module} import" if isinstance(node, ast.ImportFrom) else "import"
                yield node.lineno, f"`{source} {alias.name} as {alias.name}` re-exports {alias.name}"
    body = [node for node in file.tree.body if not _is_docstring(node) and not _is_future_import(node)]
    imports = [node for node in body if isinstance(node, (ast.Import, ast.ImportFrom))]
    if imports and all(isinstance(node, (ast.Import, ast.ImportFrom)) or _is_dunder_all(node) for node in body):
        yield 1, "module body is only imports (and `__all__`): an import path that owns nothing"


RULE = Rule(
    id="ORG-2/re-export-shim",
    title="re-export shim outside the public API",
    detector=Visitor(check),
    mode="block",
    scope=PRODUCTION.but(exclude=EXEMPT),
    fix=(
        "Import each name from the module that defines it, and repoint every importer (tests and their monkeypatch "
        "targets included) at that module, then delete the re-export. A name an extension needs belongs in the "
        "public API: `agentflow_core/extensions/**`, `agentflow_core/app/extension_api.py` or "
        "`agentflow_core/app/extension_artifacts.py`."
    ),
    example="agentflow_core/knowledge/sources/slide_deck.py:21",
    rationale=(
        "A shim gives one name two import paths. Patches aimed at the shim miss the code that runs, moving the "
        "definition silently keeps dead paths alive, and readers cannot tell which module owns the name."
    ),
)
